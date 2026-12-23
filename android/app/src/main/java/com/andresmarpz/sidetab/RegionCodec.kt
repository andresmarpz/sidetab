package com.andresmarpz.sidetab

import android.util.Log
import java.nio.ByteBuffer

/**
 * The native REGION decoder (android/regions): zstd, lz4 or raw chunks into RGBA.
 *
 * The library is absent from JVM unit tests and from a device without the arm64-v8a ABI, so
 * [available] is false there and HELLO does not offer regions. Nothing throws on this path.
 */
object RegionCodec {

    /** The codecs this build decodes, in preference order, for HELLO `regions.codecs`. */
    val codecs = listOf("zstd", "lz4", "raw")

    val available: Boolean = try {
        System.loadLibrary("sidetab_regions")
        true
    } catch (t: Throwable) {
        log("regions: native decoder unavailable (${t.javaClass.simpleName})")
        false
    }

    /**
     * Decompresses the chunk table into the direct [dst] buffer and expands RGB to RGBA.
     * Returns the RGBA bytes written (≥ 0), or a negative code from the native side.
     */
    fun decode(
        codec: Int,
        src: ByteArray,
        off: Int,
        len: Int,
        chunks: IntArray,
        dst: ByteBuffer,
    ): Int {
        if (!available) return ERROR_CODEC
        val written = nativeDecode(codec, src, off, len, chunks, dst)
        // A trap in the native export returns zero; a non-empty region always writes pixels.
        if (written == 0 && len > 0) return ERROR_DECODE
        return written
    }

    /** Returns the RGBA bytes written, or -1 bad codec, -2 chunk table, -3 decode, -4 dst, -5 big. */
    private external fun nativeDecode(
        codec: Int,
        src: ByteArray,
        off: Int,
        len: Int,
        chunks: IntArray,
        dst: ByteBuffer,
    ): Int

    /** The value a JVM test sees: a missing library, not a crash. */
    private const val ERROR_CODEC = -1
    private const val ERROR_DECODE = -3

    private fun log(message: String) {
        // android.util.Log is a stub in JVM tests; a failed library load must not throw.
        try {
            Log.i(TAG, message)
        } catch (_: Throwable) {
        }
    }

    private const val TAG = "Sidetab"
}
