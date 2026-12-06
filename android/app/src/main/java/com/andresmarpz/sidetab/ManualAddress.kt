package com.andresmarpz.sidetab

data class ParsedAddress(val address: String, val port: Int)

sealed class AddressParseResult {
    data class Ok(val parsed: ParsedAddress) : AddressParseResult()
    data class Error(val message: String) : AddressParseResult()
}

/**
 * Parses what the user types in "Add by IP": an IPv4/IPv6 literal or a hostname, with an
 * optional port, bare or bracketed. Pure Kotlin so unit tests run on the JVM.
 */
object ManualAddress {
    const val DEFAULT_PORT = 7878

    fun parse(hostInput: String, portInput: String = ""): AddressParseResult {
        val rawHost = hostInput.trim()
        val rawPort = portInput.trim()
        if (rawHost.isEmpty()) {
            return AddressParseResult.Error("Enter an IP address or hostname")
        }
        if (rawHost.contains("://") || rawHost.contains('/') || rawHost.any { it.isWhitespace() }) {
            return AddressParseResult.Error("Enter an IP address or hostname, not a URL")
        }

        var host = rawHost
        var embeddedPort: String? = null
        if (host.startsWith("[")) {
            val close = host.indexOf(']')
            if (close < 0) {
                return AddressParseResult.Error("Enter a valid IP address or hostname")
            }
            val inner = host.substring(1, close)
            val rest = host.substring(close + 1)
            if (rest.isNotEmpty()) {
                if (!rest.startsWith(":")) {
                    return AddressParseResult.Error("Enter a valid IP address or hostname")
                }
                embeddedPort = rest.substring(1)
                if (embeddedPort.isEmpty()) {
                    return AddressParseResult.Error("Enter a valid IP address or hostname")
                }
            }
            if (!isValidIpv6(inner)) {
                return AddressParseResult.Error("Enter a valid IP address or hostname")
            }
            host = inner
        } else {
            val colons = host.count { it == ':' }
            if (colons == 1) {
                val index = host.indexOf(':')
                val embedded = host.substring(index + 1)
                host = host.substring(0, index)
                embeddedPort = embedded
                if (host.isEmpty() || embedded.isEmpty()) {
                    return AddressParseResult.Error("Enter a valid IP address or hostname")
                }
            }
        }

        if (embeddedPort != null && rawPort.isNotEmpty()) {
            return AddressParseResult.Error("Enter the port in one place")
        }
        val portText = embeddedPort ?: rawPort
        val port = if (portText.isEmpty()) {
            DEFAULT_PORT
        } else {
            val parsed = portText.toIntOrNull()
                ?: return AddressParseResult.Error("Port must be between 1 and 65535")
            if (parsed !in 1..65535) {
                return AddressParseResult.Error("Port must be between 1 and 65535")
            }
            parsed
        }

        if (!isValidIpLiteral(host)) {
            if (!isValidHostname(host)) {
                return AddressParseResult.Error("Enter a valid IP address or hostname")
            }
            if (host.endsWith(".")) host = host.dropLast(1)
        }
        if (isLoopbackAddress(host)) {
            return AddressParseResult.Error(
                "Enter your computer's Wi-Fi IP address — USB connects automatically",
            )
        }
        return AddressParseResult.Ok(ParsedAddress(host, port))
    }

    fun formatHostPort(address: String, port: Int): String =
        if (address.contains(':')) "[$address]:$port" else "$address:$port"

    fun isLoopbackAddress(address: String): Boolean {
        val value = address.trim().removeSurrounding("[", "]").lowercase()
        if (value.isEmpty()) return false
        if (value == "localhost" || value.endsWith(".localhost")) return true
        if (isValidIpv4(value)) {
            if (value == "0.0.0.0") return true
            val first = value.substringBefore('.').toIntOrNull() ?: return false
            return first == 127
        }
        val groups = ipv6Groups(value) ?: return false
        if (groups.all { it == 0 }) return true
        if (groups.take(7).all { it == 0 } && groups[7] == 1) return true
        if (groups[0] == 0 && groups[1] == 0 && groups[2] == 0 && groups[3] == 0 &&
            groups[4] == 0 && groups[5] == 0xffff
        ) {
            val high = groups[6]
            return ((high shr 8) and 0xFF) == 127 || (high == 0 && groups[7] == 0)
        }
        return false
    }

    fun isValidIpLiteral(address: String): Boolean =
        isValidIpv4(address) || isValidIpv6(address)

    /** True for IPv4 169.254/16 and IPv6 fe80::/10, which no host ever advertises. */
    fun isLinkLocalAddress(address: String): Boolean {
        val value = address.trim().removeSurrounding("[", "]").lowercase()
        if (value.startsWith("169.254.")) return true
        val groups = ipv6Groups(value) ?: return false
        return (groups[0] and 0xffc0) == 0xfe80
    }

    fun isValidIpv4(address: String): Boolean {
        val parts = address.split('.')
        if (parts.size != 4) return false
        for (part in parts) {
            if (part.isEmpty() || part.length > 3) return false
            if (part.any { it !in '0'..'9' }) return false
            if (part.toInt() !in 0..255) return false
        }
        return true
    }

    fun isValidIpv6(address: String): Boolean = ipv6Groups(address) != null

    fun isValidHostname(address: String): Boolean {
        val name = address.removeSuffix(".")
        if (name.isEmpty() || name.length > 253) return false
        return name.split('.').all { label ->
            label.length in 1..63 &&
                label.all { it.isLetterOrDigit() || it == '-' } &&
                !label.startsWith('-') &&
                !label.endsWith('-')
        }
    }

    private fun ipv6Groups(address: String): IntArray? {
        val percent = address.indexOf('%')
        if (percent >= 0) {
            val zone = address.substring(percent + 1)
            if (zone.isEmpty()) return null
            if (zone.any { !(it.isLetterOrDigit() || it == '.' || it == '_' || it == '-') }) return null
            if (address.indexOf('%', percent + 1) >= 0) return null
        }
        val body = if (percent >= 0) address.substring(0, percent) else address
        if (!body.contains(':')) return null
        val doubleColon = body.indexOf("::")
        if (doubleColon >= 0) {
            if (body.indexOf("::", doubleColon + 2) >= 0) return null
            val left = parseIpv6Side(body.substring(0, doubleColon), allowIpv4AtEnd = false)
                ?: return null
            val right = parseIpv6Side(body.substring(doubleColon + 2), allowIpv4AtEnd = true)
                ?: return null
            val missing = 8 - left.size - right.size
            if (missing < 1) return null
            val out = IntArray(8)
            left.forEachIndexed { index, value -> out[index] = value }
            right.forEachIndexed { index, value -> out[8 - right.size + index] = value }
            return out
        }
        val groups = parseIpv6Side(body, allowIpv4AtEnd = true) ?: return null
        return if (groups.size == 8) groups.toIntArray() else null
    }

    private fun parseIpv6Side(side: String, allowIpv4AtEnd: Boolean): List<Int>? {
        if (side.isEmpty()) return emptyList()
        val items = side.split(':')
        val out = ArrayList<Int>(items.size)
        for ((index, item) in items.withIndex()) {
            if (item.isEmpty()) return null
            if (index == items.lastIndex && item.contains('.')) {
                if (!allowIpv4AtEnd || !isValidIpv4(item)) return null
                val octets = item.split('.').map { it.toInt() }
                out.add((octets[0] shl 8) or octets[1])
                out.add((octets[2] shl 8) or octets[3])
            } else {
                if (item.length !in 1..4) return null
                if (item.any { !it.isHexDigit() }) return null
                out.add(item.toInt(16))
            }
        }
        return out
    }

    private fun Char.isHexDigit(): Boolean =
        this in '0'..'9' || this in 'a'..'f' || this in 'A'..'F'
}
