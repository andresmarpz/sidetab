package com.andresmarpz.sidetab

import android.Manifest
import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.text.InputType
import android.util.DisplayMetrics
import android.util.Log
import android.util.TypedValue
import android.view.Display
import android.view.Gravity
import android.view.Surface
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.InputDevice
import android.view.MotionEvent
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import android.view.inputmethod.EditorInfo
import java.util.Locale
import kotlin.math.abs
import kotlin.math.roundToInt

class MainActivity : Activity(), ConnectionManager.Listener {

    private lateinit var root: FrameLayout
    private lateinit var videoLayer: FrameLayout
    private lateinit var inputView: View
    private lateinit var stillOverlay: StillOverlay
    private lateinit var cursorOverlay: CursorOverlay
    private var cursorLayer: CursorLayer? = null
    private var lastCursorShape: CursorShapeData? = null
    private var lastCursorPosition: CursorPositionData? = null

    private class CursorShapeData(val hotX: Int, val hotY: Int, val png: ByteArray)
    private class CursorPositionData(val visible: Boolean, val x: Float, val y: Float, val sampleUs: Long)
    private lateinit var statusPanel: LinearLayout
    private lateinit var statusTitle: TextView
    private lateinit var statusDetail: TextView
    private lateinit var statsText: TextView
    private lateinit var hostList: HostListView
    private lateinit var switchOverlay: SwitchOverlay

    private var manager: ConnectionManager? = null
    private var pipeline: VideoPipeline? = null
    private var touch: TouchInput? = null
    private var device: DeviceInfo? = null
    private var probing = false
    private var tilingDisabled = false
    private var lastConfig: VideoConfig? = null
    private var layoutKey: String? = null
    private var layoutGeneration = 0
    private var surfacesReady = 0
    private var tileViews: List<SurfaceView> = emptyList()
    /** Draws the tile decoders into the single surface in [tileViews] when the stream is tiled. */
    private var compositor: TileCompositor? = null

    /** Draws the hybrid native and scaled streams into the single canvas surface. */
    @Volatile
    private var canvasCompositor: CanvasCompositor? = null

    /** `--ez compose false` keeps one SurfaceView per tile, for A/B tests. */
    private var composeTiles = true

    /** `--es upscale linear|catmull5`; release builds always draw linear. */
    private var upscaleMode = "linear"

    /** `--es frontcopy damage|full` or the pref; the front-buffer copy mode of this run. */
    private var frontCopyMode = "damage"

    /** `--ez front false` stops this run from offering front-buffer present. */
    private var frontAllowed = true

    /** The §8.1 duplication self-test runs with no host connection and no overlays. */
    private var frontDupRunning = false
    private var wifiLock: WifiManager.WifiLock? = null
    private var composeFailed = false
    private var session = false
    private var statsVisible = false
    private var statusGeneration = 0
    private var lastBackPress = 0L
    private var backPressUntil = 0L
    private var pendingTitle = ""
    private var pendingDetail = ""
    private var pendingFade = false
    private val keyframeRequestedAt = HashMap<Int, Long>()

    private var hostsState: HostsState? = null
    private var hostListVisible = false
    private var hostListManual = false
    private var pairingDialog: PairingDialog? = null
    private var pairingName = ""
    private var identityDialog: PanelDialog? = null
    private var identityErrorDialog: PanelDialog? = null
    private var switchSafety: Runnable? = null
    private var pendingQrPair: PairUri? = null

    @Volatile
    private var firstPresentationPending = false

    private val ui = Handler(Looper.getMainLooper())
    private var traceFlags = ""

    private val statsTick = object : Runnable {
        override fun run() {
            refreshStats()
            ui.postDelayed(this, 1000)
        }
    }

    /** Asks again while a decoder waits for a keyframe, independent of the drop throttle. */
    private val keyframeTick = object : Runnable {
        override fun run() {
            val targets = pipeline?.keyframeTargets
            when {
                targets == null -> if (pipeline?.needsKeyframe == true) manager?.send(Protocol.keyframeRequest())
                targets != 0 -> requestKeyframe(targets)
            }
            ui.postDelayed(this, KEYFRAME_RETRY_MS)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        traceFlags = intent?.getStringExtra("trace") ?: ""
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

        manager = try {
            ConnectionManager(this, this)
        } catch (e: IdentityUnavailable) {
            Log.e(TAG, "tablet identity unavailable", e)
            showIdentityUnavailable()
            null
        }
        manager?.debugHybridAllowed = DebugHooks.hybridAllowed(this, intent)
        manager?.debugRegionsAllowed = DebugHooks.regionsAllowed(this, intent)
        manager?.debugRegionCopyAllowed = DebugHooks.regionCopyAllowed(this, intent)
        manager?.inputTrace = traceFlags.contains("touch")
        upscaleMode = DebugHooks.upscale(this, intent) ?: "linear"
        frontAllowed = DebugHooks.frontAllowed(this, intent)
        frontCopyMode = DebugHooks.frontCopy(this, intent)
            ?: prefs().getString(FrontBuffer.PREF_COPY, "damage")
            ?: "damage"
        manager?.debugFrontAllowed = frontAllowed
        manager?.frontCopy = frontCopyMode
        // The probe has to finish before HELLO, or the connection omits `present` (§4.1).
        FrontBuffer.prefetch(this)
        val inputSink = object : InputSink {
            override fun pointer(phase: Int, x: Float, y: Float, timeNanos: Long) {
                manager?.sendPointer(phase, x, y, timeNanos)
            }

            override fun scroll(dx: Float, dy: Float, timeNanos: Long) {
                manager?.sendScroll(dx, dy, timeNanos)
            }

            override fun rightClick(x: Float, y: Float, timeNanos: Long) {
                manager?.sendRightClick(x, y, timeNanos)
            }
        }
        touch = TouchInput(
            sink = inputSink,
            onThreeFinger = { onThreeFinger(it) },
            swipePx = dp(56).toFloat(),
            touchTrace = traceFlags.contains("touch"),
        )
        inputView.setOnTouchListener(touch)
        ui.postDelayed(statsTick, 1000)
        ui.postDelayed(keyframeTick, KEYFRAME_RETRY_MS)
        showHostList(manual = false)
        maybeRequestBatteryExemption()
        DebugHooks.handleIntent(this, intent, initial = true, debugActions)
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        if (intent == null) return
        setIntent(intent)
        intent.getStringExtra("trace")?.let { traceFlags = it }
        manager?.debugHybridAllowed = DebugHooks.hybridAllowed(this, intent)
        manager?.debugRegionsAllowed = DebugHooks.regionsAllowed(this, intent)
        manager?.debugRegionCopyAllowed = DebugHooks.regionCopyAllowed(this, intent)
        manager?.inputTrace = traceFlags.contains("touch")
        if (traceFlags.contains("touch") && intent.hasExtra("testGesture")) {
            runTestGesture(intent.getStringExtra("testGesture") ?: "")
        }
        upscaleMode = DebugHooks.upscale(this, intent) ?: "linear"
        frontAllowed = DebugHooks.frontAllowed(this, intent)
        frontCopyMode = DebugHooks.frontCopy(this, intent)
            ?: prefs().getString(FrontBuffer.PREF_COPY, "damage")
            ?: "damage"
        manager?.debugFrontAllowed = frontAllowed
        manager?.frontCopy = frontCopyMode
        val tiling = DebugHooks.tilingOverride(this, intent)
        if (tiling != null && tiling != tilingPref()) {
            prefs().edit().putBoolean(PREF_TILING, tiling).apply()
            recreate()
            return
        }
        DebugHooks.handleIntent(this, intent, initial = false, debugActions)
    }

    override fun onStart() {
        super.onStart()
        acquireWifiLock()
        startSession()
    }

    /**
     * Wi-Fi power save holds downlink packets until the radio's next wake (tens of ms), which
     * shows up as wire-time spikes. The low-latency lock turns power save off while this
     * activity is in the foreground with the screen on; the system ignores it otherwise.
     */
    private fun acquireWifiLock() {
        if (wifiLock?.isHeld == true) return
        wifiLock = try {
            val wifi = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
            @Suppress("DEPRECATION")
            val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            } else {
                WifiManager.WIFI_MODE_FULL_HIGH_PERF
            }
            wifi.createWifiLock(mode, "sidetab:stream").apply {
                setReferenceCounted(false)
                acquire()
            }
        } catch (t: Throwable) {
            Log.w(TAG, "wifi lock: ${t.message}")
            null
        }
    }

    private fun releaseWifiLock() {
        try {
            wifiLock?.takeIf { it.isHeld }?.release()
        } catch (_: Throwable) {
        }
        wifiLock = null
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != REQ_SCAN_QR) return
        when (resultCode) {
            RESULT_OK -> {
                val raw = data?.getStringExtra(QrScanActivity.EXTRA_QR_URI) ?: return
                when (val parsed = PairUriParser.parse(raw)) {
                    is PairUriResult.Ok -> {
                        pendingQrPair = parsed.uri
                        if (session) drainPendingQrPair()
                    }
                    PairUriResult.NotSidetab -> showQrIssue("Not a Sidetab pairing QR code")
                    is PairUriResult.UnsupportedVersion ->
                        showQrIssue("Update Sidetab to scan this QR code")
                    is PairUriResult.Invalid -> showQrIssue("This QR code is damaged or incomplete")
                }
            }
            RESULT_FIRST_USER -> showCameraProblem()
        }
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != REQ_CAMERA_PERMISSION) return
        if (grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED) {
            launchQrScan()
            return
        }
        if (shouldShowRequestPermissionRationale(Manifest.permission.CAMERA)) {
            PanelDialog(this)
                .title("Camera access needed")
                .body("Sidetab uses the camera only to scan the pairing QR code on your computer.")
                .action("Allow camera", Color.WHITE, Palette.ACCENT) { startQrScanFlow() }
                .action("Add by IP") { showAddByIpDialog() }
                .action("Cancel", Palette.MUTED) { }
                .show()
        } else {
            PanelDialog(this)
                .title("Camera permission is off")
                .body(
                    "Turn on Camera for Sidetab in Android Settings to scan QR codes, " +
                        "or add your computer by IP.",
                )
                .action("Open Settings", Color.WHITE, Palette.ACCENT) { openCameraSettings() }
                .action("Add by IP") { showAddByIpDialog() }
                .action("Cancel", Palette.MUTED) { }
                .show()
        }
    }

    override fun onResume() {
        super.onResume()
        hideSystemBars()
        cursorLayer?.predict = cursorPredictEnabled()
        cursorLayer?.setActive(true)
    }

    override fun onPause() {
        cursorLayer?.setActive(false)
        super.onPause()
    }

    /** Diagnostic-only gestures and overlays for device tests (`trace=touch`). */
    private fun runTestGesture(name: String) {
        when (name) {
            "scroll" -> runTestScrollGesture()
            "hostlist" -> showHostList(manual = true)
            "hidehosts" -> hideHostList()
            "stats" -> toggleStats()
            "switchoverlay" -> {
                switchOverlay.finishNow()
                switchOverlay.begin("Test computer", "macos")
                updateCursorObscured()
            }
            "hideswitch" -> {
                switchOverlay.finishNow()
                updateCursorObscured()
            }
            "shapes" -> runTestShapeChange()
        }
    }

    private fun runTestShapeChange() {
        fun png(size: Int, argb: Int): ByteArray {
            val bitmap = android.graphics.Bitmap.createBitmap(size, size, android.graphics.Bitmap.Config.ARGB_8888)
            bitmap.eraseColor(argb)
            val out = java.io.ByteArrayOutputStream()
            bitmap.compress(android.graphics.Bitmap.CompressFormat.PNG, 100, out)
            bitmap.recycle()
            return out.toByteArray()
        }
        val small = png(12, 0xFFFF2020.toInt())
        val large = png(48, 0xFF20A0FF.toInt())
        onCursorShape(2, 2, small)
        ui.postDelayed({ onCursorShape(6, 6, large) }, 1200L)
    }

    private fun runTestScrollGesture() {
        val view = inputView
        val w = view.width
        val h = view.height
        if (w <= 0 || h <= 0) return
        val downTime = SystemClock.uptimeMillis()
        val props = Array(2) {
            android.view.MotionEvent.PointerProperties().apply {
                id = it
                toolType = MotionEvent.TOOL_TYPE_FINGER
            }
        }
        fun send(action: Int, count: Int, x0: Float, y0: Float, x1: Float, y1: Float, delay: Long) {
            ui.postDelayed({
                val coords = Array(2) { MotionEvent.PointerCoords() }
                coords[0].x = x0
                coords[0].y = y0
                coords[1].x = x1
                coords[1].y = y1
                val now = SystemClock.uptimeMillis()
                val event = MotionEvent.obtain(
                    downTime, now, action, count, props, coords,
                    0, 0, 1f, 1f, 0, 0, InputDevice.SOURCE_TOUCHSCREEN, 0,
                )
                view.dispatchTouchEvent(event)
                event.recycle()
            }, delay)
        }
        val x0 = w * 0.35f
        val x1 = w * 0.65f
        val y0 = h * 0.45f
        val span = h * 0.2f
        send(MotionEvent.ACTION_DOWN, 1, x0, y0, 0f, 0f, 0L)
        val pointerDown = MotionEvent.ACTION_POINTER_DOWN or
            (1 shl MotionEvent.ACTION_POINTER_INDEX_SHIFT)
        send(pointerDown, 2, x0, y0, x1, y0, 40L)
        for (step in 1..8) {
            val y = y0 + span * step / 8f
            send(MotionEvent.ACTION_MOVE, 2, x0, y, x1, y, 40L + step * 16L)
        }
        val pointerUp = MotionEvent.ACTION_POINTER_UP or
            (1 shl MotionEvent.ACTION_POINTER_INDEX_SHIFT)
        send(pointerUp, 2, x0, y0 + span, x1, y0 + span, 220L)
        send(MotionEvent.ACTION_UP, 1, x0, y0 + span, 0f, 0f, 240L)
    }

    private fun cursorPredictEnabled(): Boolean = try {
        Settings.Global.getInt(contentResolver, "sidetab_cursor_predict", 0) != 0
    } catch (_: Throwable) {
        false
    }

    override fun onStop() {
        super.onStop()
        pairingDialog?.dismiss()
        pairingDialog = null
        identityDialog?.dismiss()
        identityDialog = null
        stopSession()
        releaseWifiLock()
    }

    override fun onDestroy() {
        ui.removeCallbacks(statsTick)
        ui.removeCallbacks(keyframeTick)
        switchSafety?.let { ui.removeCallbacks(it) }
        stopSession()
        identityErrorDialog?.dismiss()
        identityErrorDialog = null
        stillOverlay.release()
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
        if (hostListVisible) {
            hideHostList()
            return
        }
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

    // --- gestures ---

    private fun onThreeFinger(result: ThreeFingerGesture.Result) {
        when (result) {
            ThreeFingerGesture.Result.TAP -> toggleStats()
            ThreeFingerGesture.Result.SWIPE_LEFT -> switchComputer(1)
            ThreeFingerGesture.Result.SWIPE_RIGHT -> switchComputer(-1)
            ThreeFingerGesture.Result.SWIPE_DOWN -> showHostList(manual = true)
            ThreeFingerGesture.Result.NONE -> Unit
        }
    }

    private fun switchComputer(direction: Int) {
        if (manager?.switchHost(direction) == true) return
        val paired = hostsState?.paired.orEmpty()
        val message = when {
            paired.isEmpty() -> "No computers paired yet"
            paired.count { it.online } <= 1 && paired.any { it.active } ->
                "No other computer is online"
            else -> "No computer is active"
        }
        postStatus(message, "Three-finger swipe down for the list", true)
    }

    private fun showHostList(manual: Boolean) {
        hostListVisible = true
        hostListManual = manual
        hostList.visibility = View.VISIBLE
        statusPanel.visibility = View.GONE
        updateCursorObscured()
        hostList.render(
            hostsState ?: HostsState(emptyList(), emptyList(), null),
            pendingTitle,
            pendingDetail,
        )
    }

    private fun hideHostList() {
        if (!hostListVisible) return
        hostListVisible = false
        hostList.visibility = View.GONE
        updateCursorObscured()
        if (hostsState?.activeId == null) {
            statusPanel.visibility = View.VISIBLE
            statusTitle.text = pendingTitle
            statusDetail.text = pendingDetail
            statusDetail.visibility = if (pendingDetail.isEmpty()) View.GONE else View.VISIBLE
        } else {
            statusPanel.visibility = View.GONE
        }
    }

    // --- session ---

    private fun startSession() {
        if (frontDupRunning) return
        session = true
        val info = device
        if (info != null) {
            manager?.start(info)
            maybeStartPipeline()
            drainPendingQrPair()
            return
        }
        if (!probing) startProbe()
    }

    private fun stopSession() {
        if (!session) {
            releasePipeline()
            return
        }
        session = false
        manager?.setSink(null)
        manager?.stop()
        releasePipeline()
        stillOverlay.clear()
    }

    /**
     * Codec probing builds codec instances and takes a moment, so it runs once on a background
     * thread. The connection starts when it finishes, and the status overlay explains the wait.
     */
    private fun startProbe() {
        probing = true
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
        val screenWidth = width
        val screenHeight = height
        val panelFps = display?.supportedModes
            ?.maxOfOrNull { it.refreshRate }
            ?.roundToInt()
            ?.coerceAtLeast(30)
            ?: 60
        val density = resources.displayMetrics.densityDpi
        // The name the user sees in Android settings ("TCL TAB A1 Plus"), not the model number.
        val name = android.provider.Settings.Global.getString(contentResolver, android.provider.Settings.Global.DEVICE_NAME)
            ?.takeIf { it.isNotBlank() }
            ?: "${Build.MANUFACTURER} ${Build.MODEL}".replaceFirstChar { it.uppercase() }
        val allowTiling = tilingEnabled() && !tilingDisabled
        val forcedTiles = forcedTilesExtra()
        postStatus("Checking your display…", "Choosing the best stream size", false)
        val worker = Thread({
            val profile = DecoderCaps.probe(screenWidth, screenHeight, panelFps, allowTiling, forcedTiles)
            ui.post {
                probing = false
                val info = DeviceInfo(name, screenWidth, screenHeight, density, panelFps, profile)
                device = info
                if (!session) return@post
                manager?.start(info)
                maybeStartPipeline()
                drainPendingQrPair()
            }
        }, "sidetab-caps")
        worker.isDaemon = true
        worker.start()
    }

    private fun drainPendingQrPair() {
        val qr = pendingQrPair ?: return
        if (device == null) return
        pendingQrPair = null
        manager?.pairFromQr(qr)
    }

    private fun startQrScanFlow() {
        if (!packageManager.hasSystemFeature(PackageManager.FEATURE_CAMERA_ANY)) {
            PanelDialog(this)
                .title("No camera available")
                .body(
                    "This tablet has no camera to scan a QR code. " +
                        "Add your computer by IP instead.",
                )
                .action("Add by IP", Color.WHITE, Palette.ACCENT) { showAddByIpDialog() }
                .action("Close", Palette.MUTED) { }
                .show()
            return
        }
        if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            launchQrScan()
        } else {
            requestPermissions(arrayOf(Manifest.permission.CAMERA), REQ_CAMERA_PERMISSION)
        }
    }

    private fun launchQrScan() {
        try {
            startActivityForResult(Intent(this, QrScanActivity::class.java), REQ_SCAN_QR)
        } catch (t: Throwable) {
            showCameraProblem()
        }
    }

    private fun showCameraProblem() {
        PanelDialog(this)
            .title("Could not open camera")
            .body("Try again, or add your computer by IP.")
            .action("Try again", Color.WHITE, Palette.ACCENT) { startQrScanFlow() }
            .action("Add by IP") { showAddByIpDialog() }
            .action("Cancel", Palette.MUTED) { }
            .show()
    }

    private fun showQrIssue(message: String) {
        PanelDialog(this)
            .title("Could not use that QR code")
            .body(message)
            .action("Try again", Color.WHITE, Palette.ACCENT) { startQrScanFlow() }
            .action("Add by IP") { showAddByIpDialog() }
            .action("Cancel", Palette.MUTED) { }
            .show()
    }

    private fun openCameraSettings() {
        val intent = Intent(
            Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
            Uri.parse("package:$packageName"),
        )
        try {
            startActivity(intent)
        } catch (_: ActivityNotFoundException) {
        }
    }

    private fun showAddByIpDialog() {
        val dialog = PanelDialog(this)
            .title("Add computer by IP")
            .body("Use this when your computer doesn't appear automatically on this network.")
        val hostField = dialog.addField(
            label = "IP address or hostname",
            hint = "192.168.1.42 or my-mac.local",
            inputType = InputType.TYPE_CLASS_TEXT or
                InputType.TYPE_TEXT_VARIATION_URI or
                InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS,
            imeOptions = EditorInfo.IME_ACTION_NEXT,
        )
        val portField = dialog.addField(
            label = "Port (optional)",
            hint = "7878",
            inputType = InputType.TYPE_CLASS_NUMBER,
            imeOptions = EditorInfo.IME_ACTION_DONE,
        )
        portField.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_DONE) {
                submitAddByIp(dialog, hostField, portField)
                true
            } else {
                false
            }
        }
        dialog.action(
            "Pair",
            Color.WHITE,
            Palette.ACCENT,
            dismissOnClick = false,
        ) { submitAddByIp(dialog, hostField, portField) }
        dialog.action("Cancel", Palette.MUTED) { }
        dialog.show()
    }

    private fun submitAddByIp(dialog: PanelDialog, hostField: EditText, portField: EditText) {
        dialog.clearError()
        val text = hostField.text.toString().trim()
        if (text.startsWith("sidetab://", ignoreCase = true)) {
            when (val parsed = PairUriParser.parse(text)) {
                is PairUriResult.Ok -> {
                    dialog.dismiss()
                    pendingQrPair = parsed.uri
                    drainPendingQrPair()
                }
                PairUriResult.NotSidetab -> dialog.showError("Not a Sidetab pairing QR code")
                is PairUriResult.UnsupportedVersion ->
                    dialog.showError("Update Sidetab to scan this QR code")
                is PairUriResult.Invalid -> dialog.showError("This QR code is damaged or incomplete")
            }
            return
        }
        when (val parsed = ManualAddress.parse(text, portField.text.toString())) {
            is AddressParseResult.Error -> dialog.showError(parsed.message)
            is AddressParseResult.Ok -> {
                dialog.dismiss()
                manager?.addAndPairManualHost(parsed.parsed.address, parsed.parsed.port)
            }
        }
    }

    private fun showManualAddressMenu(entry: AvailableEntry) {
        PanelDialog(this)
            .title(entry.name)
            .action("Pair", Color.WHITE, Palette.ACCENT) { manager?.pair(entry.key) }
            .action("Remove address", Palette.RED, 0x2A1519) {
                manager?.removeManualHost(entry.key)
            }
            .action("Cancel", Palette.MUTED) { }
            .show()
    }

    /**
     * A tiled stream needs one decoder instance per tile. When two tiles fail to start, this
     * decoder cannot hold the grid: drop tiling for this session and redial without it.
     */
    private fun onTilingFailed() {
        ui.post {
            if (tilingDisabled) return@post
            tilingDisabled = true
            val current = device ?: return@post
            val profile = current.decoder ?: return@post
            val untiled = current.copy(
                decoder = profile.copy(modes = profile.modes.filter { it.tiles == 1 }),
            )
            device = untiled
            manager?.updateDevice(untiled)
            releasePipeline()
            manager?.dropConnection()
        }
    }

    private fun currentDisplay(): Display? =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            display
        } else {
            @Suppress("DEPRECATION")
            windowManager.defaultDisplay
        }

    // --- decoding and views ---

    private fun requestKeyframe(target: Int = 0) {
        val now = SystemClock.uptimeMillis()
        synchronized(this) {
            val last = keyframeRequestedAt[target] ?: 0L
            if (now - last < KEYFRAME_MIN_MS) return
            keyframeRequestedAt[target] = now
        }
        // Classic sessions keep the empty request; hybrid targets name one stream.
        manager?.send(if (target == 0) Protocol.keyframeRequest() else Protocol.keyframeRequest(target))
    }

    /** True when the picture is shown by a grid of one-decoder-per-tile surfaces. */
    private fun tiled(): Boolean {
        val config = lastConfig ?: return false
        return config.tilesX * config.tilesY > 1
    }

    /** Tiled, and the tiles are drawn into one surface by [TileCompositor]. */
    private fun composited(): Boolean = tiled() && composeTiles && !composeFailed

    private fun maybeStartPipeline() {
        if (pipeline != null) return
        val config = lastConfig ?: return
        if (tileViews.isEmpty() || surfacesReady < tileViews.size) return
        var surfaces = tileViews.map { it.holder.surface }
        if (surfaces.any { !it.isValid }) return
        if (config.hybrid != null) {
            startHybridPipeline(config, surfaces.first())
            return
        }
        var composer: TileCompositor? = null
        if (composited()) {
            val tilesX = config.tilesX
            val tilesY = config.tilesY
            composer = TileCompositor.create(
                surfaces.first(),
                tilesX,
                tilesY,
                config.widthPx / tilesX,
                config.heightPx / tilesY,
            )
            if (composer == null) {
                // No GL: fall back to one SurfaceView per tile.
                composeFailed = true
                buildVideoViews()
                applyVideoLayout(config)
                return
            }
            compositor = composer
            surfaces = composer.tileSurfaces
        }
        val profile = device?.decoder
        val presented: (Long) -> Unit = { pts ->
            stillOverlay.onPresented(pts)
            manager?.sendPresentedAck(pts)
            if (firstPresentationPending) {
                firstPresentationPending = false
                ui.post { onPictureShown() }
            }
        }
        val presentedReport: (PresentReport) -> Unit = { report ->
            manager?.sendPresented(report)
        }
        val created: VideoPipeline = if (tiled()) {
            TileStream(
                surfaces = surfaces,
                tilesX = config.tilesX,
                tilesY = config.tilesY,
                decoderName = profile?.name,
                vendorKeys = profile?.vendorKeys == true,
                onTilingFailed = { onTilingFailed() },
                requestKeyframe = { requestKeyframe() },
                onPresented = presented,
                onPresentedReport = presentedReport,
                compositor = composer,
            )
        } else {
            VideoDecoder(
                surface = surfaces.first(),
                decoderName = profile?.name,
                vendorKeys = profile?.vendorKeys == true,
                requestKeyframe = { requestKeyframe() },
                onPresented = presented,
                onPresentedReport = presentedReport,
            )
        }
        created.onConfig(config)
        pipeline = created
        manager?.setSink(created)
    }

    /**
     * The hybrid pipeline: the native picture and the scaled stream drawn into one canvas surface.
     * A compositor that cannot start counts against [HybridGate.BUDGET] and redials; past the budget
     * the redial omits hybrid until the app or OS build changes or a compositor starts.
     */
    private fun startHybridPipeline(config: VideoConfig, surface: Surface) {
        val hybrid = config.hybrid ?: return
        val rung = hybrid.scaled.firstOrNull()
        val canvas = CanvasCompositor.create(
            output = surface,
            canvasW = config.widthPx,
            canvasH = config.heightPx,
            tilesX = config.tilesX,
            tilesY = config.tilesY,
            nativePresent = hybrid.native,
            scaledMaxW = rung?.widthPx ?: 0,
            scaledMaxH = rung?.heightPx ?: 0,
            upscale = upscaleMode,
            front = config.frontBuffer,
            frontCopy = frontCopyMode,
            surfaceFormat = PixelFormat.OPAQUE,
        )
        val gate = HybridGate.read(prefs())
        val stamp = HybridGate.stamp(this)
        if (canvas == null) {
            val next = HybridGate.afterFailure(gate, stamp)
            HybridGate.write(prefs(), next)
            Log.w(TAG, "canvas compositor failed (${next.failures}/${HybridGate.BUDGET} on this build)")
            manager?.restartConnection("graphics unavailable")
            return
        }
        if (gate.failures != 0 || gate.stamp != stamp) HybridGate.write(prefs(), HybridGate.afterSuccess(stamp))
        canvasCompositor = canvas
        val presented: (Long) -> Unit = { pts ->
            stillOverlay.onPresented(pts)
            if (firstPresentationPending) {
                firstPresentationPending = false
                ui.post { onPictureShown() }
            }
        }
        val presentedReport: (PresentReport) -> Unit = { report ->
            // A late buffer reports a pts that never reached the glass; it is not acked.
            if (report.tilesPresented > 0) {
                manager?.sendPresentedAck(
                    report.ptsUs,
                    report.tabletPresentUs - report.tabletRecvFirstUs,
                    report.decodeUs,
                )
            }
            manager?.sendPresented(report.asFront(canvas.frontActive))
        }
        val created = HybridStream(
            compositor = canvas,
            config = config,
            profile = device?.decoder,
            onTilingFailed = { onTilingFailed() },
            requestKeyframe = { target -> requestKeyframe(target) },
            onPresented = presented,
            onPresentedReport = presentedReport,
        )
        created.onConfig(config)
        pipeline = created
        manager?.setSink(created)
    }

    private fun releasePipeline() {
        manager?.setSink(null)
        pipeline?.release()
        pipeline = null
        compositor?.release()
        compositor = null
        canvasCompositor?.release()
        canvasCompositor = null
        cursorLayer?.clear()
        cursorOverlay.clear()
    }

    private fun onPictureShown() {
        switchSafety?.let {
            ui.removeCallbacks(it)
            switchSafety = null
        }
        switchOverlay.pictureShown()
        if (hostListVisible && !hostListManual) hideHostList()
        updateCursorObscured()
    }

    private fun updateCursorObscured() {
        val obscured = hostListVisible ||
            switchOverlay.visibility == View.VISIBLE ||
            statsText.visibility == View.VISIBLE ||
            statusPanel.visibility == View.VISIBLE
        cursorLayer?.setObscured(obscured)
    }

    private fun cursorPaintShown(sampleUs: Long, tabletUs: Long) {
        manager?.sendCursorShown(sampleUs, tabletUs)
    }

    private fun addCursorOverlayIfNeeded() {
        if (cursorLayer != null) return
        if (cursorOverlay.parent != null) return
        videoLayer.addView(
            cursorOverlay,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.TOP or Gravity.START,
            ),
        )
    }

    private fun fallbackToCursorView() {
        if (cursorLayer == null) return
        Log.w(TAG, "cursor layer fallback to view")
        val failed = cursorLayer
        cursorLayer = null
        failed?.release()
        addCursorOverlayIfNeeded()
        lastCursorShape?.let { cursorOverlay.submitShape(it.hotX, it.hotY, it.png) }
        lastCursorPosition?.let { cursorOverlay.submitPosition(it.visible, it.x, it.y, it.sampleUs) }
    }

    private fun buildVideoViews() {
        layoutGeneration++
        val generation = layoutGeneration
        val config = lastConfig ?: return
        val tilesX = config.tilesX.coerceAtLeast(1)
        val tilesY = config.tilesY.coerceAtLeast(1)
        val tileWidth = (config.widthPx / tilesX).coerceAtLeast(2)
        val tileHeight = (config.heightPx / tilesY).coerceAtLeast(2)
        videoLayer.removeAllViews()
        surfacesReady = 0
        val hybrid = config.hybrid != null
        val composed = hybrid || composited()
        val viewCount = if (composed) 1 else tilesX * tilesY
        tileViews = (0 until viewCount).map { index ->
            val view = SurfaceView(this).apply {
                holder.setFormat(PixelFormat.OPAQUE)
                if (composed) {
                    holder.setFixedSize(config.widthPx, config.heightPx)
                } else {
                    holder.setFixedSize(tileWidth, tileHeight)
                }
            }
            view.holder.addCallback(object : SurfaceHolder.Callback {
                override fun surfaceCreated(holder: SurfaceHolder) {
                    if (generation != layoutGeneration) return
                    surfacesReady++
                    maybeStartPipeline()
                }

                override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {
                    if (generation != layoutGeneration) return
                    lastConfig?.let { applyVideoLayout(it) }
                }

                override fun surfaceDestroyed(holder: SurfaceHolder) {
                    if (generation != layoutGeneration) return
                    if (surfacesReady > 0) surfacesReady--
                    releasePipeline()
                }
            })
            videoLayer.addView(
                view,
                FrameLayout.LayoutParams(1, 1, Gravity.TOP or Gravity.START),
            )
            view
        }
        // The canvas compositor draws the stills itself in hybrid, so the overlay stays out.
        stillOverlay.visibility = if (hybrid) View.GONE else View.VISIBLE
        if (hybrid) stillOverlay.clear()
        videoLayer.addView(
            stillOverlay,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )
        addCursorOverlayIfNeeded()
    }

    // --- video layout ---

    private fun applyVideoLayout(config: VideoConfig) {
        val viewWidth = root.width
        val viewHeight = root.height
        if (viewWidth <= 0 || viewHeight <= 0) return
        val viewAspect = viewWidth.toDouble() / viewHeight
        val videoAspect = config.widthPx.toDouble() / config.heightPx
        val sameAspect = abs(viewAspect - videoAspect) <= viewAspect * 0.005
        val pictureWidth: Int
        val pictureHeight: Int
        if (sameAspect) {
            pictureWidth = viewWidth
            pictureHeight = viewHeight
        } else {
            val scale = minOf(
                viewWidth.toFloat() / config.widthPx,
                viewHeight.toFloat() / config.heightPx,
            )
            pictureWidth = (config.widthPx * scale).roundToInt().coerceAtLeast(1)
            pictureHeight = (config.heightPx * scale).roundToInt().coerceAtLeast(1)
        }
        setBounds(videoLayer, pictureWidth, pictureHeight)
        setBounds(inputView, pictureWidth, pictureHeight)

        val tilesX = config.tilesX.coerceAtLeast(1)
        val tilesY = config.tilesY.coerceAtLeast(1)
        if (tilesX * tilesY <= 1 || tileViews.size == 1) {
            val view = tileViews.firstOrNull() ?: return
            val params = view.layoutParams
            if (params.width != FrameLayout.LayoutParams.MATCH_PARENT ||
                params.height != FrameLayout.LayoutParams.MATCH_PARENT
            ) {
                view.layoutParams = FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.MATCH_PARENT,
                    FrameLayout.LayoutParams.MATCH_PARENT,
                )
            }
            val holder = view.holder
            val frame = holder.surfaceFrame
            if (frame.width() != config.widthPx || frame.height() != config.heightPx) {
                holder.setFixedSize(config.widthPx, config.heightPx)
            }
            return
        }
        tileViews.forEachIndexed { index, view ->
            val column = index % tilesX
            val row = index / tilesX
            val left = column * pictureWidth / tilesX
            val right = (column + 1) * pictureWidth / tilesX
            val top = row * pictureHeight / tilesY
            val bottom = (row + 1) * pictureHeight / tilesY
            val width = right - left
            val height = bottom - top
            val params = view.layoutParams as? FrameLayout.LayoutParams
            if (params != null && params.width == width && params.height == height &&
                params.leftMargin == left && params.topMargin == top
            ) {
                return@forEachIndexed
            }
            view.layoutParams = FrameLayout.LayoutParams(
                width,
                height,
                Gravity.TOP or Gravity.START,
            ).apply {
                leftMargin = left
                topMargin = top
            }
        }
    }

    private fun setBounds(view: View, width: Int, height: Int) {
        val params = view.layoutParams as? FrameLayout.LayoutParams
        if (params != null && params.width == width && params.height == height &&
            params.gravity == Gravity.CENTER
        ) {
            return
        }
        view.layoutParams = FrameLayout.LayoutParams(width, height, Gravity.CENTER)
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
        // No Surface.setFrameRate(fps, FIXED_SOURCE) on the tiles: SurfaceFlinger would treat
        // the app as a 60 Hz source, override its frame rate and keep the panel at 60 Hz.
    }

    /**
     * Fastest mode whose refresh rate is a whole multiple of the stream rate. A 60 fps stream on
     * a 120 Hz panel still gains: SurfaceFlinger wakes every 8.3 ms instead of 16.7, its
     * deadline is shorter and scan-out takes half as long, so every frame reaches the glass
     * sooner.
     */
    private fun pickDisplayMode(modes: List<Display.Mode>, fps: Int): Display.Mode? {
        if (modes.isEmpty()) return null
        val multiples = modes.filter { mode ->
            val ratio = mode.refreshRate / fps
            mode.refreshRate >= fps - 0.5 && abs(ratio - ratio.roundToInt()) <= 0.02 * ratio
        }
        if (multiples.isNotEmpty()) return multiples.maxBy { it.refreshRate }
        return modes.maxBy { it.refreshRate }
    }

    // --- ConnectionManager.Listener ---

    override fun onStatus(title: String, subtitle: String, fade: Boolean) {
        pendingTitle = title
        pendingDetail = subtitle
        pendingFade = fade
        if (hostListVisible) {
            hostList.setStatus(title, subtitle)
            return
        }
        if (switchOverlay.visibility == View.VISIBLE) return
        if (SystemClock.uptimeMillis() < backPressUntil) return
        setStatus(title, subtitle, fade)
    }

    override fun onHosts(state: HostsState) {
        hostsState = state
        hostList.render(state, pendingTitle, pendingDetail)
    }

    override fun onConfig(config: VideoConfig) {
        val key = layoutKeyOf(config)
        val rebuild = key != layoutKey
        val previous = lastConfig
        lastConfig = config
        val hybrid = config.hybrid != null
        // In hybrid the canvas draws the stills itself, so the overlay stays hidden and empty.
        stillOverlay.visibility = if (hybrid) View.GONE else View.VISIBLE
        if (hybrid) stillOverlay.clear() else stillOverlay.setPicture(config.widthPx, config.heightPx)
        cursorOverlay.setPicture(config.widthPx)
        cursorLayer?.setPicture(config.widthPx)
        touch?.setVideoSize(config.widthPx, config.heightPx)
        if (rebuild) {
            releasePipeline()
            layoutKey = key
            buildVideoViews()
        }
        canvasCompositor?.clearStills()
        canvasCompositor?.setFront(config.frontBuffer)
        applyVideoLayout(config)
        applyRefreshRate(config.fps)
        if (rebuild) {
            maybeStartPipeline()
        } else {
            pipeline?.onConfig(config)
            if (pipeline == null) maybeStartPipeline()
        }
        if (previous != null && previous.fps != config.fps) requestKeyframe()
    }

    /**
     * The view layout for [config]: picture, tile grid and the hybrid ladder. A different key
     * rebuilds the SurfaceViews, including a switch between hybrid and classic.
     */
    private fun layoutKeyOf(config: VideoConfig): String {
        val hybrid = config.hybrid
        val hybridKey = if (hybrid == null) {
            "classic"
        } else {
            val rungs = hybrid.scaled.joinToString(",") { "${it.widthPx}x${it.heightPx}" }
            "${if (hybrid.native) "native" else "scaled"}:$rungs"
        }
        return "${config.widthPx}x${config.heightPx}:${config.tilesX}x${config.tilesY}:$hybridKey"
    }

    override fun onStill(still: StillRegion) {
        val canvas = canvasCompositor
        if (canvas != null) {
            canvas.submitStill(still)
        } else {
            stillOverlay.submitStill(still)
        }
    }

    override fun onDirty(dirty: DirtyUpdate) {
        val canvas = canvasCompositor
        if (canvas != null) {
            canvas.submitDirty(dirty)
        } else {
            stillOverlay.submitDirty(dirty)
        }
    }

    override fun onCursorShape(hotspotX: Int, hotspotY: Int, png: ByteArray) {
        lastCursorShape = CursorShapeData(hotspotX, hotspotY, png)
        val layer = cursorLayer
        if (layer != null) layer.submitShape(hotspotX, hotspotY, png) else cursorOverlay.submitShape(hotspotX, hotspotY, png)
    }

    override fun onCursorPosition(visible: Boolean, x: Float, y: Float, sampleUs: Long) {
        lastCursorPosition = CursorPositionData(visible, x, y, sampleUs)
        val layer = cursorLayer
        if (layer != null) layer.submitPosition(visible, x, y, sampleUs) else cursorOverlay.submitPosition(visible, x, y, sampleUs)
    }

    override fun onPairPrompt(prompt: PairPrompt) {
        pairingName = prompt.name
        pairingDialog?.dismiss()
        val dialog = PairingDialog(this) { accept ->
            manager?.answerPair(accept)
        }
        pairingDialog = dialog
        dialog.setOnDismissListener {
            if (pairingDialog === dialog) pairingDialog = null
        }
        dialog.showPrompt(prompt)
    }

    override fun onPairDone(accept: Boolean, reason: String?) {
        pairingDialog?.dismiss()
        pairingDialog = null
        if (accept) {
            postStatus(
                "Paired with ${pairingName.ifEmpty { "the computer" }}",
                "It is in your list",
                true,
            )
        } else {
            val text = reason.orEmpty()
            val declined = text.isBlank() ||
                text.contains("declined", ignoreCase = true) ||
                text.equals("Pairing was declined", ignoreCase = true)
            val who = pairingName.ifEmpty { "The computer" }
            when {
                text == "busy pairing" ->
                    postStatus("$who is busy — try again in a few seconds", "", false)
                declined -> postStatus("Pairing was declined", "", false)
                else -> postStatus("Could not pair", text, false)
            }
        }
    }

    /**
     * Android's key storage could not open this tablet's identity. It is never replaced on its own
     * (every computer would have to pair again), so the user retries or resets it on purpose.
     */
    private fun showIdentityUnavailable() {
        identityErrorDialog?.dismiss()
        val dialog = PanelDialog(this)
            .title("Sidetab can't open this tablet's identity")
            .body(
                "Android's key storage did not answer. Try again in a moment, or restart the " +
                    "tablet. Resetting creates a new identity, and every computer will have to " +
                    "pair with this tablet again.",
            )
            .action("Try again") {
                identityErrorDialog = null
                recreate()
            }
            .action("Reset identity", Palette.RED, 0x2A1519) {
                identityErrorDialog = null
                confirmIdentityReset()
            }
        dialog.setCancelable(false)
        identityErrorDialog = dialog
        dialog.show()
    }

    private fun confirmIdentityReset() {
        val dialog = PanelDialog(this)
            .title("Reset this tablet's identity?")
            .body("Every computer paired with this tablet will have to pair with it again.")
            .action("Reset", Palette.RED, 0x2A1519) {
                try {
                    Identity.reset(this)
                } catch (t: Throwable) {
                    Log.e(TAG, "identity reset failed", t)
                }
                recreate()
            }
            .action("Cancel", Palette.MUTED) { showIdentityUnavailable() }
        dialog.setCancelable(false)
        identityErrorDialog = dialog
        dialog.show()
    }

    override fun onIdentityChanged(change: IdentityChange) {
        identityDialog?.dismiss()
        val dialog = PanelDialog(this)
            .title("${change.name} forgot this tablet")
            .body("Pair again to keep using it.")
            .action("Pair again", Color.WHITE, Palette.ACCENT) {
                identityDialog = null
                manager?.forgetAndPair(change.hostId)
            }
            .action("Not now", Palette.MUTED) {
                identityDialog = null
            }
        dialog.setOnDismissListener { identityDialog = null }
        identityDialog = dialog
        dialog.show()
    }

    override fun onActiveChanged(entry: HostEntry?, reason: String?) {
        if (entry == null) {
            releasePipeline()
            firstPresentationPending = false
            switchSafety?.let {
                ui.removeCallbacks(it)
                switchSafety = null
            }
            switchOverlay.finishNow()
            updateCursorObscured()
            showHostList(manual = false)
        } else {
            hideHostList()
        }
    }

    override fun onSwitchOverlay(entry: HostEntry) {
        releasePipeline()
        firstPresentationPending = true
        hideHostList()
        statusPanel.visibility = View.GONE
        switchOverlay.begin(entry.name, entry.os)
        updateCursorObscured()
        switchSafety?.let { ui.removeCallbacks(it) }
        val safety = Runnable {
            switchSafety = null
            switchOverlay.finishNow()
            postStatus("Waiting for the picture…", entry.name, false)
        }
        switchSafety = safety
        ui.postDelayed(safety, SWITCH_SAFETY_MS)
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
        updateCursorObscured()
        if (fade) {
            ui.postDelayed({
                if (generation != statusGeneration) return@postDelayed
                statusPanel.animate()
                    .alpha(0f)
                    .setDuration(400)
                    .withEndAction {
                        if (generation == statusGeneration) {
                            statusPanel.visibility = View.GONE
                            updateCursorObscured()
                        }
                    }
                    .start()
            }, 1200)
        }
    }

    private fun postStatus(title: String, subtitle: String, fade: Boolean) {
        pendingTitle = title
        pendingDetail = subtitle
        pendingFade = fade
        if (hostListVisible) {
            hostList.setStatus(title, subtitle)
            return
        }
        setStatus(title, subtitle, fade)
    }

    // --- stats overlay ---

    /** The §8.1 self-test: its own surface and compositor, no host, nothing else on screen. */
    private fun startFrontDup(front: Boolean) {
        hostListVisible = false
        hostList.visibility = View.GONE
        statusPanel.visibility = View.GONE
        stillOverlay.visibility = View.GONE
        inputView.visibility = View.GONE
        statsText.visibility = View.GONE
        var width = root.width
        var height = root.height
        val mode = currentDisplay()?.mode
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
        FrontDupSelfTest(this, root, width, height, front, frontCopyMode).start()
    }

    private fun toggleStats() {
        statsVisible = !statsVisible
        statsText.visibility = if (statsVisible) View.VISIBLE else View.GONE
        updateCursorObscured()
        refreshStats()
    }

    private fun refreshStats() {
        if (!statsVisible) return
        val stats = manager?.takeStats()
        val active = pipeline
        active?.takeDecodedCount()
        val queue = active?.inFlight ?: 0
        val dropped = active?.dropped ?: 0
        val rtt = stats?.rttMs ?: -1.0
        val rttText = if (rtt < 0) "rtt —" else String.format(Locale.US, "rtt %.0f ms", rtt)
        val config = lastConfig
        val modeText = if (config == null) {
            "no stream"
        } else {
            String.format(
                Locale.US,
                "%dx%d @ %d%s",
                config.widthPx,
                config.heightPx,
                config.fps,
                if (config.tiles > 1) " · ${config.tilesX}x${config.tilesY}" else "",
            ) + if (config.regionsCodec != null) " · regions" else ""
        }
        val decoderText = active?.activeName ?: device?.decoder?.name ?: "no decoder"
        val latency = active?.averageDecodeMs ?: -1.0
        val latencyText = if (latency < 0) {
            "decode —"
        } else {
            String.format(Locale.US, "decode %.1f ms", latency)
        }
        val hostName = hostsState?.paired?.firstOrNull { it.active }?.name
        val builder = StringBuilder()
        if (hostName != null) builder.append(hostName).append('\n')
        builder.append(
            String.format(
                Locale.US,
                "fps %.0f · %.1f Mbps · %s · queue %d · drop %d\n%s\n%s · %s",
                stats?.fps ?: 0.0,
                stats?.mbps ?: 0.0,
                rttText,
                queue,
                dropped,
                modeText,
                decoderText,
                latencyText,
            ),
        )
        active?.extraStats()?.let { builder.append('\n').append(it) }
        canvasCompositor?.let { builder.append("\npresent ").append(it.frontStatus) }
        statsText.text = builder
    }

    // --- UI ---

    private fun buildUi() {
        root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }

        videoLayer = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        root.addView(
            videoLayer,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
                Gravity.CENTER,
            ),
        )

        stillOverlay = StillOverlay(this)
        videoLayer.addView(
            stillOverlay,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )
        cursorOverlay = CursorOverlay(this)
        cursorOverlay.onShown = { sampleUs, tabletUs -> cursorPaintShown(sampleUs, tabletUs) }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && !traceFlags.contains("view")) {
            cursorLayer = try {
                CursorLayer(
                    root = root,
                    videoLayer = videoLayer,
                    onShown = { sampleUs, tabletUs -> cursorPaintShown(sampleUs, tabletUs) },
                    onUnavailable = { fallbackToCursorView() },
                    traceSf = traceFlags.contains("sf"),
                ).also { it.predict = cursorPredictEnabled() }
            } catch (t: Throwable) {
                Log.w(TAG, "cursor layer unavailable: ${t.message}")
                null
            }
        }
        addCursorOverlayIfNeeded()

        inputView = View(this).apply {
            setBackgroundColor(Color.TRANSPARENT)
            isClickable = true
        }
        root.addView(
            inputView,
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

        hostList = HostListView(this, object : HostListView.Callbacks {
            override fun onHostTapped(entry: HostEntry) = tapHost(entry)
            override fun onHostLongPressed(entry: HostEntry) = showHostMenu(entry)
            override fun onPairTapped(entry: AvailableEntry) {
                manager?.pair(entry.key)
            }

            override fun onAvailableLongPressed(entry: AvailableEntry) =
                showManualAddressMenu(entry)

            override fun onScanQrTapped() = startQrScanFlow()

            override fun onAddByIpTapped() = showAddByIpDialog()

            override fun onCloseTapped() = hideHostList()
        })
        root.addView(
            hostList,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )

        switchOverlay = SwitchOverlay(this)
        switchOverlay.onHidden = { updateCursorObscured() }
        root.addView(
            switchOverlay,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )

        setContentView(root)
        postStatus(
            "Looking for your computers…",
            "Open Sidetab on your Mac or PC, or plug in the USB cable",
            false,
        )
    }

    private fun tapHost(entry: HostEntry) {
        if (entry.conflict) {
            onIdentityChanged(IdentityChange(entry.id, entry.name))
            return
        }
        if (entry.active) {
            hideHostList()
            return
        }
        if (!entry.online) {
            postStatus("${entry.name} is offline", "Sidetab will reconnect when it is back", true)
            return
        }
        manager?.activateHost(entry.id)
    }

    private fun showHostMenu(entry: HostEntry) {
        PanelDialog(this)
            .title(entry.name)
            .action("Rename") { showRename(entry) }
            .action("Move left") { manager?.moveHost(entry.id, -1) }
            .action("Move right") { manager?.moveHost(entry.id, 1) }
            .action("Forget", Palette.RED, 0x2A1519) { confirmForget(entry) }
            .action("Cancel", Palette.MUTED) { }
            .show()
    }

    private fun showRename(entry: HostEntry) {
        val dialog = PanelDialog(this)
            .title("Rename computer")
            .body(entry.name)
        dialog.textInput(entry.name)
        dialog.action("Save") {
            val name = dialog.inputText()
            if (name.isNotEmpty()) manager?.renameHost(entry.id, name)
        }
        dialog.action("Cancel", Palette.MUTED) { }
        dialog.show()
    }

    private fun confirmForget(entry: HostEntry) {
        PanelDialog(this)
            .title("Forget ${entry.name}?")
            .body("Sidetab will close the connection and you will need to pair this computer again.")
            .action("Forget", Palette.RED, 0x2A1519) { manager?.forgetHost(entry.id) }
            .action("Cancel", Palette.MUTED) { }
            .show()
    }

    // --- debug intents (emulator tests, debug builds only) ---

    private val debugActions = object : DebugActions {
        override fun setComposeTiles(enabled: Boolean) {
            composeTiles = enabled
        }

        override fun setUsbEnabled(enabled: Boolean) {
            manager?.setUsbEnabled(enabled)
        }

        override fun runCryptoBench() {
            Thread {
                Log.i(TAG, Crypto.benchmark())
            }.start()
        }

        override fun addManualHost(address: String, port: Int): String? =
            manager?.addManualHost(address, port)

        override fun pairWhenReady(key: String) = this@MainActivity.pairWhenReady(key)

        override fun activateHostNamed(wanted: String) {
            hostsState?.paired?.firstOrNull {
                it.name.equals(wanted, ignoreCase = true) ||
                    it.name.contains(wanted, ignoreCase = true)
            }?.let {
                manager?.activateHost(it.id)
            }
        }

        override fun toggleStats() = this@MainActivity.toggleStats()

        override fun showHosts() = showHostList(manual = true)

        override fun hideHosts() = hideHostList()

        override fun switchComputer(step: Int) = this@MainActivity.switchComputer(step)

        override fun answerPair(accept: Boolean) {
            manager?.answerPair(accept)
        }

        override fun forgetFirstHost() {
            hostsState?.paired?.firstOrNull()?.let { manager?.forgetHost(it.id) }
        }

        override fun repairIdentity() {
            identityDialog?.dismiss()
            identityDialog = null
            hostsState?.paired?.firstOrNull { it.conflict }?.let {
                manager?.forgetAndPair(it.id)
            }
        }

        override fun runFrontDup(front: Boolean, copy: String) {
            if (frontDupRunning) return
            frontDupRunning = true
            frontCopyMode = copy
            ui.post { startFrontDup(front) }
        }
    }

    private fun pairWhenReady(key: String, tries: Int = 40) {
        if (device == null) {
            if (tries > 0 && session) {
                ui.postDelayed({ pairWhenReady(key, tries - 1) }, 250)
            }
            return
        }
        manager?.pair(key)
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
        if (prefs().getBoolean(PREF_BATTERY_ASKED, false)) return
        prefs().edit().putBoolean(PREF_BATTERY_ASKED, true).apply()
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

    private fun prefs() = getSharedPreferences(PREFS, MODE_PRIVATE)

    private fun tilingPref(): Boolean = prefs().getBoolean(PREF_TILING, true)

    /**
     * `adb shell am start ... --ez tiling false` disables tiled modes, for A/B tests
     * (debug builds only).
     */
    private fun tilingEnabled(): Boolean {
        DebugHooks.tilingOverride(this, intent)?.let {
            prefs().edit().putBoolean(PREF_TILING, it).apply()
            return it
        }
        return tilingPref()
    }

    /** `--es forceTiles 2x2` offers that tiled mode on a device that needs no tiles. */
    private fun forcedTilesExtra(): Pair<Int, Int>? = DebugHooks.forcedTiles(this, intent)

    private fun dp(value: Int): Int =
        (value * resources.displayMetrics.density).toInt()

    private companion object {
        const val TAG = "Sidetab"
        const val PREF_BATTERY_ASKED = "batteryAsked"
        const val PREF_TILING = "tiling"
        const val PREFS = "sidetab"
        const val KEYFRAME_MIN_MS = 250L
        const val KEYFRAME_RETRY_MS = 500L
        const val SWITCH_SAFETY_MS = 6000L
        const val REQ_SCAN_QR = 41
        const val REQ_CAMERA_PERMISSION = 42
    }
}
