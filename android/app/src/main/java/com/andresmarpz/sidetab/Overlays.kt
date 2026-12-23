package com.andresmarpz.sidetab

import android.app.Dialog
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.Window
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import kotlin.math.min

/** The dark palette the host list, pairing dialog and switch overlay share. */
object Palette {
    const val BG = 0xFF0A0D12.toInt()
    const val PANEL = 0xFF141A23.toInt()
    const val PANEL_HIGH = 0xFF1B2330.toInt()
    const val CODE = 0xFF080B10.toInt()
    const val TEXT = 0xFFF2F5F9.toInt()
    const val MUTED = 0xFF98A4B6.toInt()
    const val DIM = 0xFF647187.toInt()
    const val ACCENT = 0xFF5B9DFF.toInt()
    const val GREEN = 0xFF45D483.toInt()
    const val RED = 0xFFFF7575.toInt()
}

fun Context.dp(value: Float): Int =
    TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics).toInt()

fun Context.dp(value: Int): Int = dp(value.toFloat())

/** Keeps the tablet's system bars hidden while a dialog window is up. */
fun Window.hideSystemBars() {
    addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
        setDecorFitsSystemWindows(false)
        val controller = decorView.windowInsetsController ?: return
        controller.hide(WindowInsets.Type.systemBars())
        controller.systemBarsBehavior =
            WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
    } else {
        @Suppress("DEPRECATION")
        decorView.systemUiVisibility = (
            View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                or View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                or View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                or View.SYSTEM_UI_FLAG_FULLSCREEN
                or View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
            )
    }
}

private fun rounded(color: Int, radiusPx: Float): GradientDrawable =
    GradientDrawable().apply {
        setColor(color)
        cornerRadius = radiusPx
    }

private fun ripple(color: Int, radiusPx: Float): RippleDrawable {
    val content = rounded(color, radiusPx)
    val mask = GradientDrawable().apply {
        setColor(Color.WHITE)
        cornerRadius = radiusPx
    }
    return RippleDrawable(ColorStateList.valueOf(0x33FFFFFF), content, mask)
}

fun osLabel(os: String): String = when {
    os.startsWith("mac", ignoreCase = true) -> "macOS"
    os.startsWith("win", ignoreCase = true) -> "Windows"
    else -> "Computer"
}

fun transportLabel(transport: String): String = when (transport) {
    "usb" -> "USB"
    "wifi" -> "Wi-Fi"
    else -> ""
}

/**
 * A small OS badge: an apple silhouette for macOS, four panes for Windows, and a display for
 * anything unknown.
 */
class OsGlyphView(context: Context) : View(context) {

    var os: String = ""
        set(value) {
            field = value
            invalidate()
        }

    private val fill = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Palette.TEXT
        style = Paint.Style.FILL
    }
    private val accent = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Palette.ACCENT
        style = Paint.Style.FILL
    }
    private val path = Path()

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val size = min(width, height).toFloat()
        if (size <= 0f) return
        val cx = width / 2f
        val cy = height / 2f
        when {
            os.startsWith("mac", ignoreCase = true) -> drawApple(canvas, cx, cy, size)
            os.startsWith("win", ignoreCase = true) -> drawWindows(canvas, cx, cy, size)
            else -> drawDisplay(canvas, cx, cy, size)
        }
    }

    private fun drawApple(canvas: Canvas, cx: Float, cy: Float, size: Float) {
        val r = size * 0.30f
        path.reset()
        path.moveTo(cx, cy - r * 0.55f)
        path.cubicTo(cx - r * 0.35f, cy - r * 1.05f, cx - r * 1.15f, cy - r * 0.85f, cx - r * 1.10f, cy - r * 0.10f)
        path.cubicTo(cx - r * 1.05f, cy + r * 0.75f, cx - r * 0.45f, cy + r * 1.15f, cx, cy + r * 1.12f)
        path.cubicTo(cx + r * 0.45f, cy + r * 1.15f, cx + r * 1.05f, cy + r * 0.75f, cx + r * 1.10f, cy - r * 0.10f)
        path.cubicTo(cx + r * 1.15f, cy - r * 0.85f, cx + r * 0.35f, cy - r * 1.05f, cx, cy - r * 0.55f)
        path.close()
        canvas.drawPath(path, fill)
        val stem = Paint(fill).apply { strokeWidth = size * 0.045f; style = Paint.Style.STROKE }
        canvas.drawLine(cx, cy - r * 0.55f, cx + r * 0.12f, cy - r * 1.02f, stem)
        canvas.save()
        canvas.rotate(-32f, cx + r * 0.42f, cy - r * 0.95f)
        canvas.drawOval(
            RectF(cx + r * 0.18f, cy - r * 1.06f, cx + r * 0.72f, cy - r * 0.80f),
            accent,
        )
        canvas.restore()
    }

    private fun drawWindows(canvas: Canvas, cx: Float, cy: Float, size: Float) {
        val gap = size * 0.07f
        val pane = (size * 0.34f - gap) / 2f
        val left = cx - pane - gap / 2f
        val top = cy - pane - gap / 2f
        val radius = size * 0.035f
        val rect = RectF()
        for (row in 0..1) {
            for (column in 0..1) {
                val x = left + column * (pane + gap)
                val y = top + row * (pane + gap)
                rect.set(x, y, x + pane, y + pane)
                canvas.drawRoundRect(rect, radius, radius, if (row == column) fill else accent)
            }
        }
    }

    private fun drawDisplay(canvas: Canvas, cx: Float, cy: Float, size: Float) {
        val width = size * 0.72f
        val height = size * 0.50f
        val radius = size * 0.07f
        val rect = RectF(cx - width / 2f, cy - height / 2f, cx + width / 2f, cy + height / 2f)
        canvas.drawRoundRect(rect, radius, radius, fill)
        val stand = Paint(fill).apply { strokeWidth = size * 0.06f; strokeCap = Paint.Cap.ROUND }
        canvas.drawLine(cx, cy + height / 2f, cx, cy + height * 0.82f, stand)
        canvas.drawLine(
            cx - width * 0.18f,
            cy + height * 0.82f,
            cx + width * 0.18f,
            cy + height * 0.82f,
            stand,
        )
    }
}

/**
 * The full-screen host list: paired computers with their state, and the computers found nearby
 * that are not paired yet. It dims the last frame rather than covering it with black.
 */
class HostListView(context: Context, private val callbacks: Callbacks) : FrameLayout(context) {

    interface Callbacks {
        fun onHostTapped(entry: HostEntry)
        fun onHostLongPressed(entry: HostEntry)
        fun onPairTapped(entry: AvailableEntry)
        fun onAvailableLongPressed(entry: AvailableEntry)
        fun onScanQrTapped()
        fun onAddByIpTapped()
        fun onCloseTapped()
    }

    private val scroll = ScrollView(context).apply {
        isFillViewport = true
        clipToPadding = false
        setPadding(0, 0, 0, 0)
    }
    private val content = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(context.dp(40f), context.dp(28f), context.dp(40f), context.dp(36f))
    }
    private val title = TextView(context).apply {
        setTextColor(Palette.TEXT)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 30f)
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        text = "Computers"
    }
    private val summary = TextView(context).apply {
        setTextColor(Palette.MUTED)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
        setPadding(0, context.dp(4f), 0, 0)
    }
    private val status = TextView(context).apply {
        setTextColor(Palette.ACCENT)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
        setPadding(0, context.dp(10f), 0, 0)
        maxLines = 2
        ellipsize = TextUtils.TruncateAt.END
    }
    private val close = TextView(context).apply {
        text = "Close"
        setTextColor(Palette.TEXT)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
        gravity = Gravity.CENTER
        setPadding(context.dp(22f), context.dp(12f), context.dp(22f), context.dp(12f))
        background = ripple(Palette.PANEL_HIGH, context.dp(24f).toFloat())
        isClickable = true
        setOnClickListener { callbacks.onCloseTapped() }
    }
    private val scanQrButton = pillButton("Scan QR", Palette.ACCENT, 0x335B9DFF) {
        callbacks.onScanQrTapped()
    }
    private val addByIpButton = pillButton("Add by IP", Palette.TEXT, Palette.PANEL_HIGH) {
        callbacks.onAddByIpTapped()
    }
    private val list = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(0, context.dp(12f), 0, 0)
    }

    private var lastState: HostsState? = null
    private var lastStatus = ""

    init {
        setBackgroundColor(0xE60A0D12.toInt())
        isClickable = true
        addView(
            scroll,
            LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT),
        )
        scroll.addView(content, FrameLayout.LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT))

        val header = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val heading = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            addView(title)
            addView(summary)
        }
        header.addView(heading, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        header.addView(
            addByIpButton,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, context.dp(44f)).apply {
                marginEnd = context.dp(8f)
            },
        )
        header.addView(
            scanQrButton,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, context.dp(44f)).apply {
                marginEnd = context.dp(8f)
            },
        )
        header.addView(close, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, context.dp(48f)))
        content.addView(header, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
        content.addView(status, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
        content.addView(list, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
    }

    fun render(state: HostsState, statusTitle: String, statusDetail: String) {
        setStatus(statusTitle, statusDetail)
        if (state == lastState) return
        lastState = state
        val previousScroll = scroll.scrollY
        list.removeAllViews()
        val online = state.paired.count { it.online }
        summary.text = when {
            state.paired.isEmpty() -> "Pair your first computer to begin"
            else -> "${state.paired.size} paired · $online online"
        }
        close.visibility = if (state.activeId != null) View.VISIBLE else View.GONE
        val showActions = state.paired.isNotEmpty()
        scanQrButton.visibility = if (showActions) View.VISIBLE else View.GONE
        addByIpButton.visibility = if (showActions) View.VISIBLE else View.GONE

        if (state.paired.isEmpty()) {
            list.addView(emptyState(), fullWidth())
        } else {
            list.addView(sectionLabel("YOUR COMPUTERS"))
            for (entry in state.paired) list.addView(hostRow(entry), fullWidth())
        }

        if (state.available.isNotEmpty()) {
            list.addView(sectionLabel("AVAILABLE TO PAIR"))
            for (entry in state.available) list.addView(availableRow(entry), fullWidth())
        } else if (state.paired.isNotEmpty()) {
            list.addView(
                hint("No other computers nearby. Open Sidetab on another Mac or PC."),
                fullWidth(),
            )
        }
        list.addView(
            hint(
                "Three-finger swipe left or right to switch computers. " +
                    "Swipe down to open this list.",
            ),
            fullWidth(),
        )
        scroll.post { scroll.scrollTo(0, previousScroll) }
    }

    private fun fullWidth(): LinearLayout.LayoutParams = LinearLayout.LayoutParams(
        LinearLayout.LayoutParams.MATCH_PARENT,
        LinearLayout.LayoutParams.WRAP_CONTENT,
    )

    fun setStatus(statusTitle: String, statusDetail: String) {
        val line = if (statusDetail.isEmpty()) statusTitle else "$statusTitle · $statusDetail"
        if (line == lastStatus) return
        lastStatus = line
        status.text = line
        status.visibility = if (line.isEmpty()) View.GONE else View.VISIBLE
    }

    private fun emptyState(): View = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        background = rounded(Palette.PANEL, context.dp(20f).toFloat())
        setPadding(context.dp(28f), context.dp(28f), context.dp(28f), context.dp(30f))
        addView(TextView(context).apply {
            setTextColor(Palette.TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 22f)
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            text = "No computers yet"
        })
        addView(TextView(context).apply {
            setTextColor(Palette.MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            setPadding(0, context.dp(8f), 0, 0)
            text = "Open Sidetab on your Mac or PC. Plug in the USB cable, " +
                "scan a QR code, or add it by IP."
        })
        val buttons = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, context.dp(18f), 0, 0)
        }
        buttons.addView(
            pillButton("Scan QR code", Color.WHITE, Palette.ACCENT) { callbacks.onScanQrTapped() },
            LinearLayout.LayoutParams(0, context.dp(48f), 1f),
        )
        buttons.addView(
            pillButton("Add by IP", Palette.TEXT, Palette.PANEL_HIGH) { callbacks.onAddByIpTapped() },
            LinearLayout.LayoutParams(0, context.dp(48f), 1f).apply {
                marginStart = context.dp(12f)
            },
        )
        addView(
            buttons,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ),
        )
    }

    private fun sectionLabel(text: String): TextView = TextView(context).apply {
        this.text = text
        setTextColor(Palette.DIM)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
        letterSpacing = 0.16f
        setPadding(context.dp(4f), context.dp(18f), 0, context.dp(8f))
    }

    private fun hint(text: String): TextView = TextView(context).apply {
        this.text = text
        setTextColor(Palette.DIM)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
        setPadding(context.dp(4f), context.dp(16f), 0, 0)
        maxLines = 2
        ellipsize = TextUtils.TruncateAt.END
    }

    private fun hostRow(entry: HostEntry): View {
        val row = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(context.dp(16f), context.dp(12f), context.dp(16f), context.dp(12f))
            minimumHeight = context.dp(78f)
            background = ripple(Palette.PANEL, context.dp(20f).toFloat())
            isClickable = true
            setOnClickListener { callbacks.onHostTapped(entry) }
            setOnLongClickListener {
                callbacks.onHostLongPressed(entry)
                true
            }
        }
        val glyph = OsGlyphView(context).apply {
            os = entry.os
            layoutParams = LinearLayout.LayoutParams(context.dp(46f), context.dp(46f))
        }
        row.addView(glyph)
        val text = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(context.dp(16f), 0, context.dp(12f), 0)
        }
        text.addView(TextView(context).apply {
            this.text = entry.name
            setTextColor(Palette.TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        text.addView(TextView(context).apply {
            this.text = detailLine(entry)
            setTextColor(if (entry.conflict) Palette.RED else Palette.MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setPadding(0, context.dp(3f), 0, 0)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        row.addView(text, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        val pill = when {
            entry.active -> pill("ACTIVE", Palette.ACCENT, 0x335B9DFF)
            entry.conflict -> pill("PAIR AGAIN", Palette.RED, 0x33FF7575)
            entry.connecting -> pill("CONNECTING", Palette.MUTED, 0x1AFFFFFF)
            entry.online -> pill(transportLabel(entry.transport), Palette.MUTED, 0x1AFFFFFF)
            else -> null
        }
        if (pill != null) row.addView(pill)
        return row
    }

    private fun availableRow(entry: AvailableEntry): View {
        val row = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(context.dp(16f), context.dp(10f), context.dp(16f), context.dp(10f))
            minimumHeight = context.dp(70f)
            background = rounded(Palette.PANEL, context.dp(20f).toFloat())
        }
        val glyph = OsGlyphView(context).apply {
            os = entry.os
            layoutParams = LinearLayout.LayoutParams(context.dp(40f), context.dp(40f))
            alpha = 0.75f
        }
        row.addView(glyph)
        val text = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(context.dp(14f), 0, context.dp(10f), 0)
        }
        text.addView(TextView(context).apply {
            this.text = entry.name
            setTextColor(Palette.TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        text.addView(TextView(context).apply {
            this.text = entry.detail
            setTextColor(if (entry.pairable) Palette.MUTED else Palette.DIM)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        row.addView(text, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        if (entry.pairable) {
            row.addView(pill(if (entry.pairing) "PAIRING…" else "PAIR", Palette.ACCENT, 0x335B9DFF).apply {
                setOnClickListener { if (!entry.pairing) callbacks.onPairTapped(entry) }
            })
        }
        if (!entry.pairable) {
            row.alpha = 0.55f
        }
        if (entry.manual) {
            row.setOnLongClickListener {
                callbacks.onAvailableLongPressed(entry)
                true
            }
        }
        return row
    }

    private fun detailLine(entry: HostEntry): String {
        val os = osLabel(entry.os)
        return when {
            entry.conflict -> "$os · Forgot this tablet"
            entry.online -> {
                val transport = transportLabel(entry.transport)
                "$os · Online" + if (transport.isEmpty()) "" else " · $transport"
            }
            entry.connecting -> "$os · Connecting…"
            else -> "$os · Offline"
        }
    }

    private fun pillButton(
        text: String,
        color: Int,
        backgroundTint: Int,
        onClick: () -> Unit,
    ): TextView = TextView(context).apply {
        this.text = text
        setTextColor(color)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        gravity = Gravity.CENTER
        setPadding(context.dp(16f), 0, context.dp(16f), 0)
        background = ripple(backgroundTint, context.dp(22f).toFloat())
        isClickable = true
        setOnClickListener { onClick() }
    }

    private fun pill(text: String, color: Int, backgroundTint: Int): TextView = TextView(context).apply {
        this.text = text
        setTextColor(color)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
        letterSpacing = 0.10f
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        gravity = Gravity.CENTER
        setPadding(context.dp(12f), context.dp(7f), context.dp(12f), context.dp(7f))
        background = rounded(backgroundTint, context.dp(14f).toFloat())
        isClickable = text == "PAIR" || text == "PAIRING…"
    }
}

/**
 * A dark panel dialog in the same palette as the host list: a title, a body, full-width action
 * rows with large touch targets, and an optional text field. Used for rename, forget, the host
 * menu and the identity-changed warning.
 */
class PanelDialog(context: Context) : Dialog(context, android.R.style.Theme_Material_Dialog_NoActionBar) {

    private val panel = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        background = rounded(Palette.PANEL, context.dp(24f).toFloat())
        setPadding(context.dp(26f), context.dp(24f), context.dp(26f), context.dp(20f))
    }
    private val titleView = TextView(context).apply {
        setTextColor(Palette.TEXT)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 23f)
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
    }
    private val bodyView = TextView(context).apply {
        setTextColor(Palette.MUTED)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
        setPadding(0, context.dp(8f), 0, 0)
        visibility = View.GONE
    }
    private val rows = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(0, context.dp(12f), 0, 0)
    }
    private val errorView = TextView(context).apply {
        setTextColor(Palette.RED)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
        setPadding(0, context.dp(10f), 0, 0)
        visibility = View.GONE
    }
    private var input: EditText? = null

    init {
        requestWindowFeature(Window.FEATURE_NO_TITLE)
        setCancelable(true)
        val root = FrameLayout(context).apply {
            setPadding(context.dp(32f), context.dp(24f), context.dp(32f), context.dp(24f))
            setOnClickListener { }
        }
        panel.addView(titleView)
        panel.addView(bodyView)
        panel.addView(errorView)
        panel.addView(rows)
        val scroll = ScrollView(context).apply {
            isFillViewport = true
            setOnClickListener { }
        }
        scroll.addView(
            panel,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
            ),
        )
        val width = min(context.dp(560f), context.resources.displayMetrics.widthPixels - context.dp(80f))
        root.addView(
            scroll,
            FrameLayout.LayoutParams(width, FrameLayout.LayoutParams.WRAP_CONTENT).apply {
                gravity = Gravity.CENTER
            },
        )
        setContentView(root)
        window?.apply {
            setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT))
            setLayout(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
            addFlags(WindowManager.LayoutParams.FLAG_DIM_BEHIND)
            setDimAmount(0.66f)
            setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
        }
    }

    fun title(text: String): PanelDialog {
        titleView.text = text
        return this
    }

    fun body(text: String): PanelDialog {
        bodyView.text = text
        bodyView.visibility = View.VISIBLE
        return this
    }

    fun textInput(initial: String): EditText {
        val field = EditText(context).apply {
            setText(initial)
            setSelection(text.length)
            setTextColor(Palette.TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            setPadding(context.dp(16f), context.dp(12f), context.dp(16f), context.dp(12f))
            background = rounded(Palette.CODE, context.dp(14f).toFloat())
            inputType = android.text.InputType.TYPE_CLASS_TEXT or
                android.text.InputType.TYPE_TEXT_FLAG_CAP_WORDS
        }
        input = field
        panel.addView(
            field,
            panel.indexOfChild(errorView),
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = context.dp(14f) },
        )
        return field
    }

    fun addField(
        label: String,
        hint: String,
        initial: String = "",
        inputType: Int,
        imeOptions: Int = android.view.inputmethod.EditorInfo.IME_ACTION_NEXT,
    ): EditText {
        val labelView = TextView(context).apply {
            text = label
            setTextColor(Palette.MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            setPadding(context.dp(4f), context.dp(16f), 0, context.dp(6f))
        }
        panel.addView(
            labelView,
            panel.indexOfChild(errorView),
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ),
        )
        val field = EditText(context).apply {
            this.hint = hint
            setText(initial)
            setSelection(text.length)
            setTextColor(Palette.TEXT)
            setHintTextColor(Palette.DIM)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            setSingleLine(true)
            setPadding(context.dp(16f), context.dp(12f), context.dp(16f), context.dp(12f))
            background = rounded(Palette.CODE, context.dp(14f).toFloat())
            this.inputType = inputType
            this.imeOptions = imeOptions
        }
        input = field
        panel.addView(
            field,
            panel.indexOfChild(errorView),
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ),
        )
        return field
    }

    fun showError(message: String) {
        errorView.text = message
        errorView.visibility = View.VISIBLE
    }

    fun clearError() {
        errorView.text = ""
        errorView.visibility = View.GONE
    }

    fun inputText(): String = input?.text?.toString()?.trim().orEmpty()

    fun action(
        text: String,
        color: Int = Palette.TEXT,
        backgroundTint: Int = Palette.PANEL_HIGH,
        dismissOnClick: Boolean = true,
        onClick: () -> Unit,
    ): PanelDialog {
        val row = TextView(context).apply {
            this.text = text
            setTextColor(color)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            gravity = Gravity.CENTER
            setPadding(context.dp(18f), context.dp(15f), context.dp(18f), context.dp(15f))
            background = ripple(backgroundTint, context.dp(16f).toFloat())
            isClickable = true
            setOnClickListener {
                if (dismissOnClick) dismiss()
                onClick()
            }
        }
        rows.addView(
            row,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = context.dp(8f) },
        )
        return this
    }

    override fun show() {
        super.show()
        window?.hideSystemBars()
    }
}

/** The numeric-comparison dialog: the code, the host name, Pair and Cancel. */
class PairingDialog(context: Context, private val onDecision: (Boolean) -> Unit) :
    Dialog(context, android.R.style.Theme_Material_Dialog_NoActionBar) {

    private val glyph = OsGlyphView(context)
    private val name = TextView(context)
    private val kind = TextView(context)
    private val code = TextView(context)
    private val instruction = TextView(context)
    private val cancel = TextView(context)
    private val pair = TextView(context)

    init {
        requestWindowFeature(Window.FEATURE_NO_TITLE)
        setCancelable(false)
        val root = FrameLayout(context).apply {
            setOnClickListener { }
            setPadding(context.dp(32f), context.dp(24f), context.dp(32f), context.dp(24f))
        }
        val panel = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            background = rounded(Palette.PANEL, context.dp(26f).toFloat())
            setPadding(context.dp(32f), context.dp(30f), context.dp(32f), context.dp(26f))
        }
        glyph.layoutParams = LinearLayout.LayoutParams(context.dp(58f), context.dp(58f))
        name.apply {
            setTextColor(Palette.TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 27f)
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            gravity = Gravity.CENTER
            setPadding(0, context.dp(14f), 0, 0)
            maxLines = 2
        }
        kind.apply {
            setTextColor(Palette.MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            gravity = Gravity.CENTER
            setPadding(0, context.dp(5f), 0, 0)
        }
        code.apply {
            setTextColor(Palette.ACCENT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 43f)
            typeface = Typeface.MONOSPACE
            letterSpacing = 0.08f
            gravity = Gravity.CENTER
            setPadding(context.dp(24f), context.dp(16f), context.dp(24f), context.dp(16f))
            background = rounded(Palette.CODE, context.dp(16f).toFloat())
        }
        instruction.apply {
            setTextColor(Palette.MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            gravity = Gravity.CENTER
            setPadding(context.dp(8f), context.dp(16f), context.dp(8f), context.dp(18f))
        }
        val buttons = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        cancel.apply {
            text = "Cancel"
            setTextColor(Palette.MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            gravity = Gravity.CENTER
            setPadding(context.dp(24f), context.dp(15f), context.dp(24f), context.dp(15f))
            background = ripple(Palette.PANEL_HIGH, context.dp(24f).toFloat())
            isClickable = true
        }
        pair.apply {
            text = "Pair"
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            gravity = Gravity.CENTER
            setPadding(context.dp(30f), context.dp(15f), context.dp(30f), context.dp(15f))
            background = ripple(Palette.ACCENT, context.dp(24f).toFloat())
            isClickable = true
        }
        cancel.setOnClickListener {
            onDecision(false)
            dismiss()
        }
        pair.setOnClickListener {
            setWaiting()
            onDecision(true)
        }
        buttons.addView(cancel, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        buttons.addView(
            pair,
            LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginStart = context.dp(12f)
            },
        )
        panel.addView(glyph)
        panel.addView(name)
        panel.addView(kind)
        panel.addView(
            code,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                topMargin = context.dp(18f)
            },
        )
        panel.addView(instruction)
        panel.addView(buttons, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
        val width = min(context.dp(620f), context.resources.displayMetrics.widthPixels - context.dp(80f))
        root.addView(
            panel,
            FrameLayout.LayoutParams(width, FrameLayout.LayoutParams.WRAP_CONTENT).apply {
                gravity = Gravity.CENTER
            },
        )
        setContentView(root)
        window?.apply {
            setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT))
            setLayout(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
            addFlags(WindowManager.LayoutParams.FLAG_DIM_BEHIND)
            setDimAmount(0.66f)
            hideSystemBars()
        }
    }

    fun showPrompt(prompt: PairPrompt) {
        glyph.os = prompt.os
        name.text = prompt.name
        kind.text = if (prompt.transport == "usb") "USB cable" else "Wi-Fi"
        code.text = prompt.code
        instruction.text = "Check that your computer shows this code."
        cancel.isEnabled = true
        pair.isEnabled = true
        show()
    }

    fun setWaiting() {
        instruction.text = "Waiting for the computer…"
        cancel.isEnabled = false
        pair.isEnabled = false
        pair.alpha = 0.6f
        cancel.alpha = 0.6f
    }
}

/**
 * Covers the screen while another computer becomes active: a dimmed last frame plus the computer
 * name and OS glyph for about a second. The dim goes away when the first new frame is on screen;
 * the name stays its full second either way.
 */
class SwitchOverlay(context: Context) : FrameLayout(context) {

    /** Called when the overlay has fully left the screen. */
    var onHidden: (() -> Unit)? = null

    private val ui = Handler(Looper.getMainLooper())
    private val scrim = View(context).apply { setBackgroundColor(0x99000000.toInt()) }
    private val card = LinearLayout(context).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = Gravity.CENTER_VERTICAL
        background = rounded(Palette.PANEL, context.dp(24f).toFloat())
        setPadding(context.dp(26f), context.dp(20f), context.dp(32f), context.dp(20f))
        elevation = context.dp(12f).toFloat()
    }
    private val glyph = OsGlyphView(context)
    private val name = TextView(context)
    private val kind = TextView(context)

    private var pictureShown = false
    private var cardHidden = false

    private val hideCard = Runnable {
        card.animate().alpha(0f).setDuration(280).withEndAction {
            cardHidden = true
            hideIfDone()
        }.start()
    }

    init {
        isClickable = true
        visibility = View.GONE
        addView(scrim, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT))
        glyph.layoutParams = LinearLayout.LayoutParams(context.dp(54f), context.dp(54f))
        val text = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(context.dp(18f), 0, 0, 0)
        }
        name.apply {
            setTextColor(Palette.TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 26f)
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        }
        kind.apply {
            setTextColor(Palette.MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            setPadding(0, context.dp(3f), 0, 0)
        }
        text.addView(name)
        text.addView(kind)
        card.addView(glyph)
        card.addView(text)
        addView(card, LayoutParams(LayoutParams.WRAP_CONTENT, LayoutParams.WRAP_CONTENT).apply {
            gravity = Gravity.CENTER
        })
    }

    fun begin(hostName: String, os: String) {
        ui.removeCallbacks(hideCard)
        pictureShown = false
        cardHidden = false
        name.text = hostName
        kind.text = "${osLabel(os)} · switching"
        glyph.os = os
        card.animate().cancel()
        card.alpha = 1f
        card.visibility = View.VISIBLE
        scrim.animate().cancel()
        scrim.alpha = 1f
        scrim.visibility = View.VISIBLE
        animate().cancel()
        alpha = 1f
        visibility = View.VISIBLE
        ui.postDelayed(hideCard, 1000)
    }

    fun pictureShown() {
        pictureShown = true
        scrim.animate().alpha(0f).setDuration(200).start()
        hideIfDone()
    }

    fun finishNow() {
        ui.removeCallbacks(hideCard)
        animate().cancel()
        card.animate().cancel()
        scrim.animate().cancel()
        visibility = View.GONE
        alpha = 1f
        card.alpha = 1f
        scrim.alpha = 1f
        cardHidden = false
        pictureShown = false
        onHidden?.invoke()
    }

    private fun hideIfDone() {
        if (pictureShown && cardHidden) {
            visibility = View.GONE
            alpha = 1f
            onHidden?.invoke()
        }
    }
}
