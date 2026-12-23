package com.andresmarpz.sidetab

import android.app.Activity
import android.graphics.Bitmap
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
import android.util.Log
import android.view.Gravity
import android.view.Surface
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.widget.FrameLayout
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.Random
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * Debug-only GL replay test. Feeds identical generated frame sequences to the old full-redraw
 * compositor and the damage compositor, reads their output pixels back and compares them exactly.
 * Also counts GL work per frame for representative workloads.
 *
 * Start: adb shell am start -n com.andresmarpz.sidetab/.ReplayActivity --es mode fuzz
 */
class ReplayActivity : Activity(), SurfaceHolder.Callback {

    private var canvasW = 200
    private var canvasH = 136
    private var mode = "fuzz"
    private var sequences = 2000
    private var tilesX = 2
    private var tilesY = 2
    private var nativePresent = true
    private var upscale = "catmull5"
    private var scaledMaxW = 100
    private var scaledMaxH = 68

    private lateinit var root: FrameLayout
    private val views = arrayOfNulls<SurfaceView>(2)
    private val ready = IntArray(2)
    private val surfacesReady = CountDownLatch(2)
    private var legacy: CanvasCompositor? = null
    private var damage: CanvasCompositor? = null
    private var producer: Producer? = null
    private val ui = Handler(Looper.getMainLooper())

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        mode = intent?.getStringExtra("mode") ?: "fuzz"
        sequences = intent?.getIntExtra("sequences", 2000) ?: 2000
        var upscaleIn = "linear"
        if (mode == "counts") {
            canvasW = 2400
            canvasH = 1600
            tilesX = 1
            tilesY = 1
            nativePresent = false
            upscaleIn = intent?.getStringExtra("upscale")?.takeIf { it == "catmull5" || it == "linear" } ?: "linear"
            upscale = upscaleIn
            scaledMaxW = 1632
            scaledMaxH = 1088
        }
        Log.i(TAG, "REPLAY start mode=$mode canvas=${canvasW}x$canvasH sequences=$sequences")
        root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        setContentView(root)
        for (index in 0 until 2) {
            val view = SurfaceView(this).apply {
                holder.setFormat(PixelFormat.OPAQUE)
                holder.setFixedSize(canvasW, canvasH)
            }
            view.holder.addCallback(this)
            views[index] = view
            root.addView(
                view,
                FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.MATCH_PARENT,
                    FrameLayout.LayoutParams.MATCH_PARENT,
                    Gravity.CENTER,
                ),
            )
        }
    }

    override fun surfaceCreated(holder: SurfaceHolder) {
        val index = if (views[0]?.holder === holder) 0 else 1
        if (ready[index] != 0) return
        ready[index] = 1
        surfacesReady.countDown()
        if (surfacesReady.count == 0L) {
            Thread({ startReplay() }, "sidetab-replay").start()
        }
    }

    override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) = Unit

    override fun surfaceDestroyed(holder: SurfaceHolder) = Unit

    private fun startReplay() {
        var ok = false
        try {
            val legacyCompositor = CanvasCompositor.create(
                output = views[0]!!.holder.surface,
                canvasW = canvasW,
                canvasH = canvasH,
                tilesX = tilesX,
                tilesY = tilesY,
                nativePresent = nativePresent,
                scaledMaxW = scaledMaxW,
                scaledMaxH = scaledMaxH,
                upscale = upscale,
                front = false,
                frontCopy = "damage",
                surfaceFormat = PixelFormat.OPAQUE,
                fadeMs = if (mode == "fade") 60L else 0L,
                legacyFull = true,
                testOutput = true,
            )
            val damageCompositor = CanvasCompositor.create(
                output = views[1]!!.holder.surface,
                canvasW = canvasW,
                canvasH = canvasH,
                tilesX = tilesX,
                tilesY = tilesY,
                nativePresent = nativePresent,
                scaledMaxW = scaledMaxW,
                scaledMaxH = scaledMaxH,
                upscale = upscale,
                front = false,
                frontCopy = "damage",
                surfaceFormat = PixelFormat.OPAQUE,
                fadeMs = if (mode == "fade") 60L else 0L,
                legacyFull = false,
                testOutput = true,
            )
            if (legacyCompositor == null || damageCompositor == null) {
                Log.e(TAG, "REPLAY failed compositor create legacy=${legacyCompositor != null} damage=${damageCompositor != null}")
                return
            }
            legacy = legacyCompositor
            damage = damageCompositor
            val prod = Producer(legacyCompositor, damageCompositor)
            if (!prod.ready) {
                Log.e(TAG, "REPLAY failed producer EGL")
                return
            }
            producer = prod
            ok = when (mode) {
                "counts" -> runCounts()
                "fade" -> runFade()
                else -> runFuzz()
            }
        } catch (t: Throwable) {
            Log.e(TAG, "REPLAY exception ${t.javaClass.simpleName} ${t.message}")
            Log.e(TAG, Log.getStackTraceString(t))
        } finally {
            try {
                legacy?.release()
                damage?.release()
            } catch (_: Throwable) {
            }
        }
        Log.i(TAG, "REPLAY done ok=$ok")
        ui.postDelayed({ finish() }, 200)
    }

    // --- fuzz replay ---

    private fun runFuzz(): Boolean {
        val a = legacy!!
        val b = damage!!
        val rnd = Random(0x51DE7ABL)
        var pts = 1_000_000L
        var actions = 0
        var switches = 0

        // Initial exact background and one scaled frame.
        val initRegion = regionMessage(pts++, listOf(PixelRect(0, 0, canvasW, canvasH)), seed = 7)
        if (!applyRegion(a, b, initRegion, copyEnabled = false, ptsUs = pts - 1)) return false
        if (!applyBase(a, b, pts++, BaseKind.SCALED, seed = 3)) return false
        if (!compareOutputs(a, b, "init")) return false

        var seq = 0
        while (seq < sequences) {
            if (seq % 250 == 0) {
                val full = (seq / 250) % 2 == 0
                a.replaySetFullRedraw(full)
                if (full) switches++
            }
            val steps = 1 + rnd.nextInt(5)
            for (step in 0 until steps) {
                pts++
                val roll = rnd.nextInt(100)
                val ok = when {
                    roll < 24 -> {
                        // Small REGION: one or two 64 px blocks.
                        val rects = randomBlockRects(rnd, max = 2)
                        applyRegion(a, b, regionMessage(pts, rects, seed = rnd.nextInt(1_000_000)), false, pts)
                    }
                    roll < 33 -> {
                        // Copy-only REGION between two whole 64x64 blocks.
                        applyCopyRegion(a, b, pts, rnd)
                    }
                    roll < 48 -> {
                        val rect = randomBlockRects(rnd, max = 1)[0]
                        applyStill(a, b, pts, rect, seed = rnd.nextInt(1_000_000))
                    }
                    roll < 60 -> {
                        // DIRTY + matching video frame: the normal hybrid pairing.
                        val rects = randomBlockRects(rnd, max = 2)
                        val update = DirtyUpdate(pts, rects)
                        a.submitDirty(update)
                        b.submitDirty(update)
                        val kind = if (rnd.nextBoolean()) BaseKind.SCALED else BaseKind.TILES
                        applyBase(a, b, pts, kind, seed = rnd.nextInt(1_000_000))
                    }
                    roll < 70 -> {
                        // Whole canvas DIRTY: every block shows video for the next frames.
                        val update = DirtyUpdate(pts, listOf(PixelRect(0, 0, canvasW, canvasH)))
                        a.submitDirty(update)
                        b.submitDirty(update)
                        applyBase(a, b, pts, BaseKind.SCALED, seed = rnd.nextInt(1_000_000))
                    }
                    roll < 82 -> applyBase(a, b, pts, BaseKind.SCALED, seed = rnd.nextInt(1_000_000))
                    roll < 91 -> applyBase(a, b, pts, BaseKind.TILES, seed = rnd.nextInt(1_000_000))
                    roll < 96 -> {
                        val rects = listOf(PixelRect(0, 0, canvasW, canvasH))
                        applyRegion(a, b, regionMessage(pts, rects, seed = rnd.nextInt(1_000_000)), false, pts)
                    }
                    else -> {
                        a.clearStills()
                        b.clearStills()
                        waitBoth(a, b)
                    }
                }
                if (!ok) {
                    Log.e(TAG, "REPLAY step action failed seq=$seq step=$step")
                    return false
                }
                actions++
                if (!compareOutputs(a, b, "seq=$seq step=$step roll=$roll")) return false
            }
            seq++
        }
        Log.i(TAG, "REPLAY fuzz pass sequences=$seq actions=$actions fullRedrawSwitches=$switches exact=true")
        return true
    }

    private fun randomBlockRects(rnd: Random, max: Int): List<PixelRect> {
        val blocksX = (canvasW + 63) / 64
        val blocksY = (canvasH + 63) / 64
        val count = 1 + rnd.nextInt(max)
        val out = ArrayList<PixelRect>(count)
        val used = BooleanArray(blocksX * blocksY)
        var tries = 0
        while (out.size < count && tries++ < 20) {
            val bx = rnd.nextInt(blocksX)
            val by = rnd.nextInt(blocksY)
            if (used[by * blocksX + bx]) continue
            used[by * blocksX + bx] = true
            val x = bx * 64
            val y = by * 64
            val w = minOf(64, canvasW - x)
            val h = minOf(64, canvasH - y)
            out.add(PixelRect(x, y, w, h))
        }
        return if (out.isEmpty()) listOf(PixelRect(0, 0, minOf(64, canvasW), minOf(64, canvasH))) else out
    }

    private fun applyCopyRegion(a: CanvasCompositor, b: CanvasCompositor, pts: Long, rnd: Random): Boolean {
        val fullBlocksX = canvasW / 64
        val fullBlocksY = canvasH / 64
        if (fullBlocksX < 2 || fullBlocksY < 1) return applyRegion(a, b, regionMessage(pts, listOf(PixelRect(0, 0, 64, 64)), 1), false, pts)
        val sx = rnd.nextInt(fullBlocksX) * 64
        val sy = rnd.nextInt(maxOf(1, fullBlocksY)) * 64
        var dx = rnd.nextInt(fullBlocksX) * 64
        var dy = sy
        if (dx == sx && dy == sy) dx = ((dx / 64 + 1) % fullBlocksX) * 64
        val payload = regionCopyWithCopy(pts, RegionCopy(sx, sy, dx, dy, 64, 64), emptyList(), ByteArray(0))
        val update = try {
            Protocol.parseRegion(payload, payload.size, canvasW, canvasH, regionMaxRawBytes(canvasW, canvasH), copyEnabled = true)
        } catch (t: Throwable) {
            Log.e(TAG, "REPLAY parse copy failed ${t.message}")
            return false
        }
        a.submitRegion(update, payload, System.nanoTime() / 1000L) { _, _ -> }
        b.submitRegion(update, payload, System.nanoTime() / 1000L) { _, _ -> }
        return waitBoth(a, b)
    }

    private fun applyRegion(
        a: CanvasCompositor,
        b: CanvasCompositor,
        payload: ByteArray,
        copyEnabled: Boolean,
        ptsUs: Long,
    ): Boolean {
        val update = try {
            Protocol.parseRegion(payload, payload.size, canvasW, canvasH, regionMaxRawBytes(canvasW, canvasH), copyEnabled)
        } catch (t: Throwable) {
            Log.e(TAG, "REPLAY parse region failed ${t.message}")
            return false
        }
        a.submitRegion(update, payload, System.nanoTime() / 1000L) { _, _ -> }
        b.submitRegion(update, payload, System.nanoTime() / 1000L) { _, _ -> }
        return waitBoth(a, b)
    }

    private fun applyStill(
        a: CanvasCompositor,
        b: CanvasCompositor,
        pts: Long,
        rect: PixelRect,
        seed: Int,
    ): Boolean {
        val png = pngFor(rect.width, rect.height, seed)
        val still = StillRegion(pts, rect.x, rect.y, rect.width, rect.height, png)
        a.submitStill(still)
        b.submitStill(still)
        return waitBoth(a, b)
    }

    private fun applyBase(
        a: CanvasCompositor,
        b: CanvasCompositor,
        pts: Long,
        kind: BaseKind,
        seed: Int,
    ): Boolean {
        val p = producer ?: return false
        val renderNs = System.nanoTime() - 2_000_000L
        if (kind == BaseKind.SCALED) {
            p.drawScaled(0, seed)
            p.drawScaled(1, seed)
            val width = if (seed % 5 == 0) maxOf(8, scaledMaxW - 16) else scaledMaxW
            val height = if (seed % 5 == 0) maxOf(8, scaledMaxH - 12) else scaledMaxH
            a.submitScaled(renderNs, pts, width, height) { }
            b.submitScaled(renderNs, pts, width, height) { }
        } else {
            val mask = (1 shl (tilesX * tilesY)) - 1
            p.drawTiles(0, mask, seed)
            p.drawTiles(1, mask, seed)
            val frames = IntArray(tilesX * tilesY) { 1 }
            a.submit(frames, renderNs, pts) { }
            b.submit(frames, renderNs, pts) { }
        }
        return waitBoth(a, b)
    }

    private fun waitBoth(a: CanvasCompositor, b: CanvasCompositor): Boolean {
        val aIdle = a.replayAwaitIdle(2_000L)
        val bIdle = b.replayAwaitIdle(2_000L)
        if (!aIdle || !bIdle) {
            Log.e(TAG, "REPLAY idle timeout a=$aIdle b=$bIdle")
            return false
        }
        return true
    }

    private fun compareOutputs(a: CanvasCompositor, b: CanvasCompositor, label: String): Boolean {
        val pa = a.replayReadOutput()
        val pb = b.replayReadOutput()
        if (pa == null || pb == null) {
            Log.e(TAG, "REPLAY readback failed $label")
            return false
        }
        if (pa.size != pb.size) {
            Log.e(TAG, "REPLAY size mismatch $label ${pa.size} vs ${pb.size}")
            return false
        }
        var index = 0
        while (index < pa.size) {
            if (pa[index] != pb[index] || pa[index + 1] != pb[index + 1] || pa[index + 2] != pb[index + 2]) {
                val pixel = index / 4
                val x = pixel % canvasW
                val y = pixel / canvasW
                Log.e(
                    TAG,
                    "REPLAY MISMATCH $label x=$x y=$y ref=${pa[index].toInt() and 0xFF},${pa[index + 1].toInt() and 0xFF},${pa[index + 2].toInt() and 0xFF} " +
                        "got=${pb[index].toInt() and 0xFF},${pb[index + 1].toInt() and 0xFF},${pb[index + 2].toInt() and 0xFF}",
                )
                return false
            }
            index += 4
        }
        return true
    }

    // --- fade replay ---

    private fun runFade(): Boolean {
        val a = legacy!!
        val b = damage!!
        var pts = 1_000_000L
        if (!applyRegion(a, b, regionMessage(pts++, listOf(PixelRect(0, 0, canvasW, canvasH)), 5), false, pts - 1)) return false
        if (!applyBase(a, b, pts++, BaseKind.SCALED, 6)) return false
        if (!compareOutputs(a, b, "fade-init")) return false
        // A still over video fades in; wait for the fade to finish and compare.
        val rect = PixelRect(64, 64, 64, 64)
        if (!applyStill(a, b, pts++, rect, 9)) return false
        if (!compareOutputs(a, b, "fade-end")) return false
        // DIRTY clears a fading block; it must stop at video and match.
        if (!applyStill(a, b, pts++, rect, 12)) return false
        val dirty = DirtyUpdate(pts, listOf(rect))
        a.submitDirty(dirty)
        b.submitDirty(dirty)
        if (!applyBase(a, b, pts, BaseKind.SCALED, 15)) return false
        pts++
        if (!compareOutputs(a, b, "fade-cleared")) return false
        Log.i(TAG, "REPLAY fade pass exact=true")
        return true
    }

    // --- GL work counts ---

    private class Accumulator {
        var ops = 0L
        var clearPixels = 0L
        var drawPixels = 0L
        var uploads = 0L
        var uploadBytes = 0L

        fun add(s: GlWork.Snapshot) {
            ops += s.ops
            clearPixels += s.clearPixels
            drawPixels += s.drawPixels
            uploads += s.uploads
            uploadBytes += s.uploadBytes
        }
    }

    private fun runCounts(): Boolean {
        val a = legacy!!
        val b = damage!!
        var pts = 1_000_000L
        if (!applyRegion(a, b, regionMessage(pts++, listOf(PixelRect(0, 0, canvasW, canvasH)), 11), false, pts - 1)) return false
        if (!compareOutputs(a, b, "count-init")) return false

        val workloads = listOf("typing", "scroll", "drag", "video", "fullvideo")
        val canvasPixels = canvasW.toLong() * canvasH
        for (workload in workloads) {
            // Every workload starts from an exact full-canvas still over a scaled base.
            if (!applyRegion(a, b, regionMessage(pts++, listOf(PixelRect(0, 0, canvasW, canvasH)), 21), false, pts - 1)) return false
            if (!applyBase(a, b, pts++, BaseKind.SCALED, 31)) return false
            if (workload == "drag" || workload == "video") {
                val vw = if (workload == "drag") minOf(canvasW, 320) else minOf(canvasW, 832)
                val vh = if (workload == "drag") minOf(canvasH, 256) else minOf(canvasH, 448)
                val dirty = DirtyUpdate(pts, blockRectsFor(64, 64, vw, vh))
                a.submitDirty(dirty)
                b.submitDirty(dirty)
                if (!applyBase(a, b, pts, BaseKind.SCALED, 32)) return false
                pts++
            } else if (workload == "fullvideo") {
                val dirty = DirtyUpdate(pts, listOf(PixelRect(0, 0, canvasW, canvasH)))
                a.submitDirty(dirty)
                b.submitDirty(dirty)
                if (!applyBase(a, b, pts, BaseKind.SCALED, 32)) return false
                pts++
            }
            if (!waitBoth(a, b)) return false

            val accA = Accumulator()
            val accB = Accumulator()
            val frames = 5
            for (frame in 0 until frames) {
                pts++
                val framePts = pts
                a.replayResetGlWork()
                b.replayResetGlWork()
                val ok = when (workload) {
                    "typing" -> {
                        val bx = (frame * 3) % ((canvasW + 63) / 64)
                        val by = 4 + (frame % 4)
                        val rect = PixelRect(bx * 64, by * 64, minOf(64, canvasW - bx * 64), minOf(64, canvasH - by * 64))
                        applyRegion(a, b, regionMessage(framePts, listOf(rect), 100 + frame), false, framePts)
                    }
                    "scroll" -> {
                        val y = ((frame + 1) * 64) % canvasH
                        val h = minOf(64, canvasH - y)
                        applyRegion(a, b, regionMessage(framePts, listOf(PixelRect(0, y, canvasW, h)), 200 + frame), false, framePts)
                    }
                    "drag", "video" -> {
                        val vw = if (workload == "drag") minOf(canvasW, 320) else minOf(canvasW, 832)
                        val vh = if (workload == "drag") minOf(canvasH, 256) else minOf(canvasH, 448)
                        val dirty = DirtyUpdate(framePts, blockRectsFor(64, 64, vw, vh))
                        a.submitDirty(dirty)
                        b.submitDirty(dirty)
                        applyBase(a, b, framePts, BaseKind.SCALED, 300 + frame)
                    }
                    else -> applyBase(a, b, framePts, BaseKind.SCALED, 400 + frame)
                }
                if (!ok) return false
                accA.add(a.replayGlWork())
                accB.add(b.replayGlWork())
            }
            if (!compareOutputs(a, b, "count-$workload")) return false
            fun per(x: Long) = "%.1f".format(x.toDouble() / frames)
            Log.i(
                TAG,
                "REPLAY work $workload frames=$frames canvas=$canvasPixels legacy=" +
                    "ops/frame:${per(accA.ops)} clearPx/frame:${per(accA.clearPixels)} drawPx/frame:${per(accA.drawPixels)} " +
                    "pixels/frame:${per(accA.clearPixels + accA.drawPixels)} passes/frame:${"%.3f".format((accA.clearPixels + accA.drawPixels).toDouble() / canvasPixels / frames)} " +
                    "uploads/frame:${per(accA.uploads)} bytes/frame:${per(accA.uploadBytes)} damage=" +
                    "ops/frame:${per(accB.ops)} clearPx/frame:${per(accB.clearPixels)} drawPx/frame:${per(accB.drawPixels)} " +
                    "pixels/frame:${per(accB.clearPixels + accB.drawPixels)} passes/frame:${"%.3f".format((accB.clearPixels + accB.drawPixels).toDouble() / canvasPixels / frames)} " +
                    "uploads/frame:${per(accB.uploads)} bytes/frame:${per(accB.uploadBytes)}",
            )
        }
        return true
    }

    private fun blockRectsFor(x: Int, y: Int, w: Int, h: Int): List<PixelRect> {
        val out = ArrayList<PixelRect>()
        val x0 = (x / 64) * 64
        val y0 = (y / 64) * 64
        var by = y0
        while (by < y + h && by < canvasH) {
            var bx = x0
            while (bx < x + w && bx < canvasW) {
                val rw = minOf(64, canvasW - bx)
                val rh = minOf(64, canvasH - by)
                out.add(PixelRect(bx, by, rw, rh))
                bx += 64
            }
            by += 64
        }
        return out
    }

    // --- message builders ---

    private fun regionMessage(pts: Long, rects: List<PixelRect>, seed: Int): ByteArray {
        val chunks = ArrayList<ByteArray>()
        for (rect in rects) {
            val pixels = rgbPattern(rect.width, rect.height, seed)
            var offset = 0
            while (offset < pixels.size) {
                val end = minOf(offset + CHUNK_RAW, pixels.size)
                chunks.add(pixels.copyOfRange(offset, end))
                offset = end
            }
        }
        return buildRegion(pts, refresh = rects.size == 1 && rects[0].width == canvasW && rects[0].height == canvasH,
            copies = emptyList(), rects = rects, chunks = chunks)
    }

    private fun regionCopyWithCopy(
        pts: Long,
        copy: RegionCopy,
        rects: List<PixelRect>,
        rgb: ByteArray,
    ): ByteArray {
        val chunks = ArrayList<ByteArray>()
        if (rgb.isNotEmpty()) chunks.add(rgb)
        return buildRegion(pts, refresh = false, copies = listOf(copy), rects = rects, chunks = chunks)
    }

    private fun buildRegion(
        pts: Long,
        refresh: Boolean,
        copies: List<RegionCopy>,
        rects: List<PixelRect>,
        chunks: List<ByteArray>,
    ): ByteArray {
        var header = 10
        if (copies.isNotEmpty()) header += 2 + copies.size * 12
        header += 2 + rects.size * 8
        header += 2 + chunks.size * 8
        val dataSize = chunks.sumOf { it.size }
        val buffer = ByteBuffer.allocate(header + dataSize).order(ByteOrder.BIG_ENDIAN)
        buffer.putLong(pts)
        var flags = if (refresh) Protocol.REGION_FLAG_REFRESH else 0
        if (copies.isNotEmpty()) flags = flags or Protocol.REGION_FLAG_COPIES
        buffer.put(flags.toByte())
        buffer.put(Protocol.REGION_CODEC_RAW.toByte())
        if (copies.isNotEmpty()) {
            buffer.putShort(copies.size.toShort())
            for (copy in copies) {
                buffer.putShort(copy.sx.toShort())
                buffer.putShort(copy.sy.toShort())
                buffer.putShort(copy.dx.toShort())
                buffer.putShort(copy.dy.toShort())
                buffer.putShort(copy.width.toShort())
                buffer.putShort(copy.height.toShort())
            }
        }
        buffer.putShort(rects.size.toShort())
        for (rect in rects) {
            buffer.putShort(rect.x.toShort())
            buffer.putShort(rect.y.toShort())
            buffer.putShort(rect.width.toShort())
            buffer.putShort(rect.height.toShort())
        }
        buffer.putShort(chunks.size.toShort())
        for (chunk in chunks) {
            buffer.putInt(chunk.size)
            buffer.putInt(chunk.size)
        }
        for (chunk in chunks) buffer.put(chunk)
        return buffer.array()
    }

    private fun rgbPattern(width: Int, height: Int, seed: Int): ByteArray {
        val out = ByteArray(width * height * 3)
        var at = 0
        for (y in 0 until height) {
            for (x in 0 until width) {
                out[at++] = ((x * 3 + seed) and 0xFF).toByte()
                out[at++] = ((y * 5 + seed * 7) and 0xFF).toByte()
                out[at++] = ((x + y + seed * 13) and 0xFF).toByte()
            }
        }
        return out
    }

    private val pngCache = HashMap<Long, ByteArray>()

    private fun pngFor(width: Int, height: Int, seed: Int): ByteArray {
        val key = (width.toLong() shl 32) xor (height.toLong() shl 8) xor (seed and 7).toLong()
        pngCache[key]?.let { return it }
        val bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
        val pixels = IntArray(width * height)
        val s = seed and 7
        for (y in 0 until height) {
            for (x in 0 until width) {
                val r = (x * 2 + s) and 0xFF
                val g = (y * 3 + s * 5) and 0xFF
                val b = (x + y + s * 11) and 0xFF
                pixels[y * width + x] = 0xFF000000.toInt() or (r shl 16) or (g shl 8) or b
            }
        }
        bitmap.setPixels(pixels, 0, width, 0, 0, width, height)
        val stream = ByteArrayOutputStream()
        bitmap.compress(Bitmap.CompressFormat.PNG, 100, stream)
        bitmap.recycle()
        val bytes = stream.toByteArray()
        pngCache[key] = bytes
        return bytes
    }

    private enum class BaseKind { SCALED, TILES }

    // --- synthetic video frame producer ---

    private inner class Producer(private val a: CanvasCompositor, private val b: CanvasCompositor) {
        private val display: EGLDisplay = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        private val context: EGLContext
        private val targets = arrayOfNulls<EGLSurface>(2)
        private val scaled = arrayOfNulls<EGLSurface>(2)
        private val tiles = Array(2) { arrayOfNulls<EGLSurface>(tilesX * tilesY) }
        val ready: Boolean

        init {
            val version = IntArray(2)
            if (display == EGL14.EGL_NO_DISPLAY || !EGL14.eglInitialize(display, version, 0, version, 1)) {
                context = EGL14.EGL_NO_CONTEXT
                ready = false
            } else {
                val attribs = intArrayOf(
                    EGL14.EGL_RED_SIZE, 8,
                    EGL14.EGL_GREEN_SIZE, 8,
                    EGL14.EGL_BLUE_SIZE, 8,
                    EGL14.EGL_ALPHA_SIZE, 8,
                    EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
                    EGL14.EGL_SURFACE_TYPE, EGL14.EGL_WINDOW_BIT,
                    EGL14.EGL_NONE,
                )
                val configs = arrayOfNulls<EGLConfig>(1)
                val count = IntArray(1)
                if (!EGL14.eglChooseConfig(display, attribs, 0, configs, 0, 1, count, 0) || count[0] < 1) {
                    context = EGL14.EGL_NO_CONTEXT
                    ready = false
                } else {
                    context = EGL14.eglCreateContext(
                        display,
                        configs[0],
                        EGL14.EGL_NO_CONTEXT,
                        intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE),
                        0,
                    )
                    if (context == EGL14.EGL_NO_CONTEXT) {
                        ready = false
                    } else {
                        var ok = true
                        for (i in 0 until 2) {
                            val comp = if (i == 0) a else b
                            scaled[i] = createWindowSurface(configs[0], comp.scaledSurface)
                            if (scaled[i] == EGL14.EGL_NO_SURFACE) ok = false
                            if (nativePresent) {
                                val surfaces = comp.tileSurfaces
                                for (t in tiles[i].indices) {
                                    if (t >= surfaces.size) {
                                        ok = false
                                        break
                                    }
                                    tiles[i][t] = createWindowSurface(configs[0], surfaces[t])
                                    if (tiles[i][t] == EGL14.EGL_NO_SURFACE) ok = false
                                }
                            }
                        }
                        ready = ok
                    }
                }
            }
        }

        private fun createWindowSurface(config: EGLConfig?, surface: Surface): EGLSurface =
            if (config == null) EGL14.EGL_NO_SURFACE
            else EGL14.eglCreateWindowSurface(display, config, surface, intArrayOf(EGL14.EGL_NONE), 0)

        fun drawScaled(index: Int, seed: Int) {
            draw(scaled[index] ?: return, scaledMaxW, scaledMaxH, seed)
        }

        fun drawTiles(index: Int, mask: Int, seed: Int) {
            val count = tilesX * tilesY
            for (t in 0 until count) {
                if ((mask and (1 shl t)) == 0) continue
                draw(tiles[index][t] ?: continue, canvasW / tilesX, canvasH / tilesY, seed + t * 97)
            }
        }

        private fun draw(target: EGLSurface, width: Int, height: Int, seed: Int) {
            if (!EGL14.eglMakeCurrent(display, target, target, context)) return
            GLES20.glDisable(GLES20.GL_SCISSOR_TEST)
            GLES20.glViewport(0, 0, width, height)
            val r = ((seed * 37) and 0x7F) / 255f + 0.1f
            val g = ((seed * 73) and 0x7F) / 255f + 0.1f
            val b = ((seed * 19) and 0x7F) / 255f + 0.1f
            GLES20.glClearColor(r, g, b, 1f)
            GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
            GLES20.glEnable(GLES20.GL_SCISSOR_TEST)
            val sw = maxOf(4, width / 3)
            val sh = maxOf(4, height / 3)
            val sx = (seed * 13) % maxOf(1, width - sw)
            val sy = (seed * 17) % maxOf(1, height - sh)
            GLES20.glScissor(sx, sy, sw, sh)
            GLES20.glClearColor(1f - r, 1f - g, 1f - b, 1f)
            GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
            GLES20.glDisable(GLES20.GL_SCISSOR_TEST)
            EGL14.eglSwapBuffers(display, target)
        }
    }

    companion object {
        private const val TAG = "SidetabReplay"
        private const val CHUNK_RAW = 1_048_576
    }
}
