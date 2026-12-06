package com.andresmarpz.sidetab

import android.content.Intent
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.os.Bundle
import android.util.Size
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.camera.core.CameraSelector
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageProxy
import androidx.camera.core.Preview
import androidx.camera.core.resolutionselector.ResolutionSelector
import androidx.camera.core.resolutionselector.ResolutionStrategy
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.core.content.ContextCompat
import com.google.zxing.BinaryBitmap
import com.google.zxing.NotFoundException
import com.google.zxing.PlanarYUVLuminanceSource
import com.google.zxing.common.HybridBinarizer
import com.google.zxing.qrcode.QRCodeReader
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.min

/**
 * Full-screen QR scanner backed by CameraX and the zxing core reader, so it works on tablets
 * without Google Play Services. It returns the raw URI and lets the caller parse it.
 */
class QrScanActivity : ComponentActivity() {

    private lateinit var previewView: PreviewView
    private lateinit var banner: TextView
    private lateinit var border: ViewfinderOverlay

    private val cameraExecutor = Executors.newSingleThreadExecutor()
    private val reader = QRCodeReader()
    private val delivered = AtomicBoolean(false)
    private val ui = android.os.Handler(android.os.Looper.getMainLooper())
    private var yBuffer: ByteArray? = null

    private val hideBanner = Runnable {
        banner.animate().alpha(0f).setDuration(180).withEndAction {
            banner.visibility = View.GONE
        }.start()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        buildUi()
        window.hideSystemBars()
        startCamera()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) window.hideSystemBars()
    }

    override fun onDestroy() {
        ui.removeCallbacks(hideBanner)
        cameraExecutor.shutdown()
        super.onDestroy()
    }

    private fun buildUi() {
        val root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }

        previewView = PreviewView(this).apply {
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            )
            scaleType = PreviewView.ScaleType.FILL_CENTER
        }
        root.addView(previewView)

        border = ViewfinderOverlay(this)
        root.addView(
            border,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )

        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(28f), dp(18f), dp(28f), dp(18f))
        }
        val text = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
        }
        text.addView(TextView(this).apply {
            this.text = "Scan QR code"
            setTextColor(Palette.TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 22f)
            typeface = android.graphics.Typeface.create("sans-serif-medium", android.graphics.Typeface.NORMAL)
        })
        text.addView(TextView(this).apply {
            this.text = "Point the camera at the QR code shown in Sidetab on your computer"
            setTextColor(Palette.MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setPadding(0, dp(4f), 0, 0)
        })
        topBar.addView(text, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        topBar.addView(TextView(this).apply {
            this.text = "Cancel"
            setTextColor(Palette.TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            gravity = Gravity.CENTER
            setPadding(dp(22f), dp(12f), dp(22f), dp(12f))
            background = rounded(Palette.PANEL_HIGH, dp(24f).toFloat())
            isClickable = true
            setOnClickListener {
                setResult(RESULT_CANCELED)
                finish()
            }
        }, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, dp(48f)))
        root.addView(
            topBar,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.TOP,
            ),
        )

        banner = TextView(this).apply {
            setTextColor(Palette.TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            gravity = Gravity.CENTER
            setPadding(dp(20f), dp(12f), dp(20f), dp(12f))
            background = rounded(0xCC141A23.toInt(), dp(20f).toFloat())
            visibility = View.GONE
            alpha = 0f
        }
        root.addView(
            banner,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL,
            ).apply { bottomMargin = dp(48f) },
        )

        setContentView(root)
    }

    private fun startCamera() {
        val future = ProcessCameraProvider.getInstance(this)
        future.addListener({
            try {
                val provider = future.get()
                val hasBack = provider.hasCamera(CameraSelector.DEFAULT_BACK_CAMERA)
                val hasFront = provider.hasCamera(CameraSelector.DEFAULT_FRONT_CAMERA)
                if (!hasBack && !hasFront) {
                    failScan("No camera available")
                    return@addListener
                }
                val selector = if (hasBack) {
                    CameraSelector.DEFAULT_BACK_CAMERA
                } else {
                    CameraSelector.DEFAULT_FRONT_CAMERA
                }
                val preview = Preview.Builder().build().also {
                    it.surfaceProvider = previewView.surfaceProvider
                }
                val analysis = ImageAnalysis.Builder()
                    .setResolutionSelector(
                        ResolutionSelector.Builder()
                            .setResolutionStrategy(
                                ResolutionStrategy(
                                    Size(1280, 720),
                                    ResolutionStrategy.FALLBACK_RULE_CLOSEST_HIGHER_THEN_LOWER,
                                ),
                            )
                            .build(),
                    )
                    .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
                    .setOutputImageFormat(ImageAnalysis.OUTPUT_IMAGE_FORMAT_YUV_420_888)
                    .build()
                analysis.setAnalyzer(cameraExecutor) { image -> analyze(image) }
                provider.unbindAll()
                provider.bindToLifecycle(this, selector, preview, analysis)
            } catch (t: Throwable) {
                failScan("Could not open camera")
            }
        }, ContextCompat.getMainExecutor(this))
    }

    private fun analyze(image: ImageProxy) {
        try {
            if (delivered.get()) return
            if (image.planes.isEmpty()) return
            val plane = image.planes[0]
            val rowStride = plane.rowStride
            val height = image.height
            val width = image.width
            if (rowStride <= 0 || height <= 0 || width <= 0) return
            val needed = rowStride * height
            var data = yBuffer
            if (data == null || data.size < needed) {
                data = ByteArray(needed)
                yBuffer = data
            }
            val buffer = plane.buffer
            buffer.rewind()
            val copy = min(buffer.remaining(), data.size)
            buffer.get(data, 0, copy)
            if (copy < data.size) java.util.Arrays.fill(data, copy, data.size, 0)

            val source = PlanarYUVLuminanceSource(data, rowStride, height, 0, 0, width, height, false)
            val result = try {
                reader.decode(BinaryBitmap(HybridBinarizer(source)))
            } catch (t: NotFoundException) {
                null
            } catch (t: Throwable) {
                null
            }
            if (result == null) return

            when (val parsed = PairUriParser.parse(result.text)) {
                is PairUriResult.Ok -> {
                    if (delivered.compareAndSet(false, true)) {
                        val value = result.text
                        runOnUiThread {
                            setResult(RESULT_OK, Intent().putExtra(EXTRA_QR_URI, value))
                            finish()
                        }
                    }
                }
                PairUriResult.NotSidetab ->
                    showBanner("Not a Sidetab pairing QR code", Palette.TEXT)
                is PairUriResult.UnsupportedVersion ->
                    showBanner("Update Sidetab to scan this QR code", Palette.RED)
                is PairUriResult.Invalid ->
                    showBanner("This QR code is damaged or incomplete", Palette.RED)
            }
        } catch (t: Throwable) {
            // A frame that cannot be read is not an error; the next one may work.
        } finally {
            image.close()
        }
    }

    private fun showBanner(message: String, color: Int) {
        runOnUiThread {
            ui.removeCallbacks(hideBanner)
            banner.text = message
            banner.setTextColor(color)
            banner.visibility = View.VISIBLE
            banner.animate().cancel()
            banner.alpha = 1f
            ui.postDelayed(hideBanner, 2500)
        }
    }

    private fun failScan(message: String) {
        runOnUiThread {
            if (isFinishing) return@runOnUiThread
            setResult(RESULT_FIRST_USER, Intent().putExtra(EXTRA_SCAN_ERROR, message))
            finish()
        }
    }

    private fun dp(value: Float): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics).toInt()

    private fun rounded(color: Int, radius: Float): android.graphics.drawable.GradientDrawable =
        android.graphics.drawable.GradientDrawable().apply {
            setColor(color)
            cornerRadius = radius
        }

    companion object {
        const val EXTRA_QR_URI = "qrUri"
        const val EXTRA_SCAN_ERROR = "scanError"
    }
}

/** Dims everything but a centered square and draws accent corner brackets around it. */
private class ViewfinderOverlay(context: android.content.Context) : View(context) {

    private val scrim = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = 0x99000000.toInt() }
    private val brackets = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Palette.ACCENT
        style = Paint.Style.STROKE
        strokeWidth = dp(3f)
        strokeCap = Paint.Cap.ROUND
    }

    private fun dp(value: Float): Float =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics)

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val side = min(width, height).toFloat() * 0.62f
        if (side <= 0f) return
        val left = (width - side) / 2f
        val top = (height - side) / 2f
        val inset = dp(2f)
        val radius = dp(20f)

        val hole = Path().apply {
            addRoundRect(RectF(left, top, left + side, top + side), radius, radius, Path.Direction.CW)
        }
        val scrimPath = Path().apply {
            fillType = Path.FillType.EVEN_ODD
            addRect(0f, 0f, width.toFloat(), height.toFloat(), Path.Direction.CW)
            addPath(hole)
        }
        canvas.drawPath(scrimPath, scrim)

        val length = dp(34f)
        val l = left + inset
        val t = top + inset
        val r = left + side - inset
        val b = top + side - inset
        canvas.drawLine(l, t + length, l, t, brackets)
        canvas.drawLine(l, t, l + length, t, brackets)
        canvas.drawLine(r - length, t, r, t, brackets)
        canvas.drawLine(r, t, r, t + length, brackets)
        canvas.drawLine(l, b - length, l, b, brackets)
        canvas.drawLine(l, b, l + length, b, brackets)
        canvas.drawLine(r - length, b, r, b, brackets)
        canvas.drawLine(r, b, r, b - length, brackets)
    }
}
