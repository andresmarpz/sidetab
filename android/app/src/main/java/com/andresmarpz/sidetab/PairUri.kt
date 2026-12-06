package com.andresmarpz.sidetab

import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.charset.CodingErrorAction
import java.util.Base64

data class PairUri(
    val hostId: String,
    val name: String,
    val addresses: List<String>,
    val port: Int,
    val tokenBytes: ByteArray,
)

sealed class PairUriResult {
    data class Ok(val uri: PairUri) : PairUriResult()
    data object NotSidetab : PairUriResult()
    data class UnsupportedVersion(val version: Int) : PairUriResult()
    data class Invalid(val detail: String) : PairUriResult()
}

/**
 * The `sidetab://pair?…` URI a computer shows as a QR code. Strict, pure Kotlin (no android.net
 * or android.util) so unit tests run on the JVM.
 */
object PairUriParser {
    const val SUPPORTED_VERSION = 1
    private const val MAX_INPUT = 1024
    private const val PREFIX = "sidetab://"
    private const val DEFAULT_PORT = 7878
    private const val MAX_NAME_CHARS = 64
    private const val MAX_ADDRESSES = 8

    fun parse(raw: String, allowLoopback: Boolean = false): PairUriResult {
        val text = raw.trim()
        if (text.length > MAX_INPUT) return PairUriResult.Invalid("This QR code is too long")
        if (!text.startsWith(PREFIX, ignoreCase = true)) return PairUriResult.NotSidetab
        val rest = text.substring(PREFIX.length)
        if (!rest.startsWith("pair?")) return PairUriResult.Invalid("Not a pairing link")
        val query = rest.substring("pair?".length)

        val params = LinkedHashMap<String, String>()
        if (query.isEmpty()) return PairUriResult.Invalid("Missing parameters")
        for (segment in query.split('&')) {
            if (segment.isEmpty()) continue
            val equals = segment.indexOf('=')
            if (equals <= 0) return PairUriResult.Invalid("Malformed parameter")
            val key = segment.substring(0, equals)
            val value = percentDecode(segment.substring(equals + 1))
                ?: return PairUriResult.Invalid("Malformed escape")
            if (params.containsKey(key)) return PairUriResult.Invalid("Duplicate parameter")
            params[key] = value
        }

        val version = params["v"]?.toIntOrNull()
            ?: return PairUriResult.Invalid("Missing version")
        if (version != SUPPORTED_VERSION) return PairUriResult.UnsupportedVersion(version)

        val hostId = params["id"].orEmpty()
        if (hostId.length != 32 || hostId.any { !it.isHexDigit() }) {
            return PairUriResult.Invalid("Bad host id")
        }

        val addressesRaw = params["a"] ?: return PairUriResult.Invalid("Missing address")
        val entries = addressesRaw.split(',').filter { it.isNotEmpty() }
        if (entries.isEmpty() || entries.size > MAX_ADDRESSES) {
            return PairUriResult.Invalid("Bad address list")
        }
        for (entry in entries) {
            if (entry.contains('%')) return PairUriResult.Invalid("Address with a zone")
            if (!ManualAddress.isValidIpLiteral(entry)) {
                return PairUriResult.Invalid("Bad address")
            }
            if (!allowLoopback && ManualAddress.isLoopbackAddress(entry)) {
                return PairUriResult.Invalid("Loopback address")
            }
            if (ManualAddress.isLinkLocalAddress(entry)) {
                return PairUriResult.Invalid("Link-local address")
            }
        }

        val port = params["p"]?.let {
            it.toIntOrNull() ?: return PairUriResult.Invalid("Bad port")
        } ?: DEFAULT_PORT
        if (port !in 1..65535) return PairUriResult.Invalid("Bad port")

        val tokenText = params["t"] ?: return PairUriResult.Invalid("Missing token")
        val tokenBytes = decodeBase64UrlNoPad(tokenText)
            ?: return PairUriResult.Invalid("Bad token")
        if (tokenBytes.size != 16) return PairUriResult.Invalid("Bad token")

        // Same cleaning as mDNS names: drops bidi overrides and zero-width characters too.
        val name = DiscoveryRules.sanitizeName(
            params["n"].orEmpty().filter { it.code >= 0x20 && it.code !in 0x7f..0x9f },
        ).take(MAX_NAME_CHARS)

        return PairUriResult.Ok(
            PairUri(
                hostId = hostId,
                name = name,
                addresses = entries,
                port = port,
                tokenBytes = tokenBytes,
            ),
        )
    }

    fun decodeBase64UrlNoPad(text: String): ByteArray? {
        if (text.isEmpty()) return null
        if (text.length % 4 == 1) return null
        for (c in text) {
            val allowed = c in 'A'..'Z' || c in 'a'..'z' || c in '0'..'9' || c == '-' || c == '_'
            if (!allowed) return null
        }
        val padded = buildString {
            append(text.replace('-', '+').replace('_', '/'))
            repeat((4 - text.length % 4) % 4) { append('=') }
        }
        return try {
            Base64.getDecoder().decode(padded)
        } catch (t: Throwable) {
            null
        }
    }

    fun encodeBase64UrlNoPad(bytes: ByteArray): String =
        Base64.getUrlEncoder().withoutPadding().encodeToString(bytes)

    private fun percentDecode(text: String): String? {
        val input = text.toByteArray(Charsets.UTF_8)
        val out = ByteArrayOutputStream(input.size)
        var index = 0
        while (index < input.size) {
            val value = input[index].toInt() and 0xFF
            if (value == 0x25) {
                if (index + 2 >= input.size) return null
                val high = hexValue(input[index + 1].toInt() and 0xFF)
                val low = hexValue(input[index + 2].toInt() and 0xFF)
                if (high < 0 || low < 0) return null
                out.write((high shl 4) or low)
                index += 3
            } else {
                out.write(value)
                index++
            }
        }
        val decoder = Charsets.UTF_8.newDecoder()
            .onMalformedInput(CodingErrorAction.REPORT)
            .onUnmappableCharacter(CodingErrorAction.REPORT)
        return try {
            decoder.decode(ByteBuffer.wrap(out.toByteArray())).toString()
        } catch (t: CharacterCodingException) {
            null
        }
    }

    private fun hexValue(value: Int): Int = when (value) {
        in '0'.code..'9'.code -> value - '0'.code
        in 'a'.code..'f'.code -> value - 'a'.code + 10
        in 'A'.code..'F'.code -> value - 'A'.code + 10
        else -> -1
    }

    private fun Char.isHexDigit(): Boolean =
        this in '0'..'9' || this in 'a'..'f'
}
