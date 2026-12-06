package com.andresmarpz.sidetab

import java.net.InetAddress

/** Limits and checks for unauthenticated mDNS input (anyone on the LAN can advertise _sidetab._tcp). */
object DiscoveryRules {
    const val MAX_NSD_CANDIDATES = 64
    const val MAX_RESOLVE_QUEUE = 32
    const val ENDPOINT_COOLDOWN_MS = 30_000L
    const val MAX_NAME_CHARS = 64

    fun validPort(port: Int): Boolean = port in 1..65535

    /** Not loopback, multicast or the unspecified address. */
    fun usableAddress(address: InetAddress): Boolean =
        !address.isLoopbackAddress && !address.isMulticastAddress && !address.isAnyLocalAddress

    /**
     * NSD candidates are keyed by name AND endpoint, so a rogue service reusing a real service's
     * name cannot overwrite the real host's address.
     */
    fun nsdKey(serviceName: String, address: String, port: Int): String =
        "nsd:$serviceName@$address:$port"

    /** Key of one (host, endpoint) pair in the failed-endpoint cooldown map. */
    fun endpointKey(hostId: String, address: String, port: Int): String = "$hostId@$address:$port"

    /**
     * Drops control and format characters (C0/C1 controls, bidi controls, zero-width characters,
     * BOM), collapses whitespace runs to one space, trims, and truncates to
     * MAX_NAME_CHARS code points.
     */
    fun sanitizeName(raw: String): String {
        val out = StringBuilder()
        var pendingSpace = false
        var index = 0
        while (index < raw.length) {
            val codePoint = raw.codePointAt(index)
            index += Character.charCount(codePoint)
            if (Character.isWhitespace(codePoint) || codePoint == ' '.code) {
                pendingSpace = out.isNotEmpty()
                continue
            }
            if (isDropped(codePoint)) continue
            if (pendingSpace) {
                out.append(' ')
                pendingSpace = false
            }
            out.appendCodePoint(codePoint)
        }
        var end = 0
        var written = 0
        while (end < out.length && written < MAX_NAME_CHARS) {
            end += Character.charCount(out.codePointAt(end))
            written++
        }
        return out.substring(0, end)
    }

    /**
     * Controls (Cc: C0, DEL, C1) and format characters (Cf: bidi overrides and isolates, LRM/RLM,
     * ALM, zero-width spaces/joiners, BOM), so a name cannot hide or reorder text in the UI.
     */
    private fun isDropped(codePoint: Int): Boolean = when (Character.getType(codePoint)) {
        Character.CONTROL.toInt(), Character.FORMAT.toInt() -> true
        else -> false
    }

    /**
     * Picks the endpoint to dial: the first option (in preference order) whose cooldown has expired;
     * if every option is cooling down, the one whose cooldown ends first, so a host that is merely
     * offline keeps being retried at the normal backoff. Null only for an empty list.
     */
    fun <T> pick(
        options: List<T>,
        keyOf: (T) -> String,
        cooldownUntil: Map<String, Long>,
        now: Long,
    ): T? {
        var soonest: T? = null
        var soonestUntil = Long.MAX_VALUE
        for (option in options) {
            val until = cooldownUntil[keyOf(option)] ?: 0L
            if (until <= now) return option
            if (until < soonestUntil) {
                soonest = option
                soonestUntil = until
            }
        }
        return soonest
    }
}
