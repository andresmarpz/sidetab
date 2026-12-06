package com.andresmarpz.sidetab

import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo

/** Test hooks for emulator/adb tooling. Only in debug builds; src/release has a no-op twin. */
object DebugHooks {

    /** Handles the debug extras (compose, usb, addHost, pairHost, activateHost, showStats, ...). */
    fun handleIntent(context: Context, intent: Intent?, initial: Boolean, actions: DebugActions) {
        if ((context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0) return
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
        if (intent.getStringExtra("selftest") == "frontdup") {
            actions.runFrontDup(
                front = intent.getBooleanExtra("front", true),
                copy = intent.getStringExtra("frontcopy")?.takeIf { it == "full" || it == "damage" } ?: "damage",
            )
        }
    }

    /** The `--ez tiling` override, or null when absent. */
    fun tilingOverride(context: Context, intent: Intent?): Boolean? {
        if ((context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0) return null
        return if (intent != null && intent.hasExtra("tiling")) {
            intent.getBooleanExtra("tiling", true)
        } else {
            null
        }
    }

    /** The `--ez hybrid false` switch; hybrid stays on unless the extra turns it off. */
    fun hybridAllowed(context: Context, intent: Intent?): Boolean {
        if ((context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0) return true
        return intent?.getBooleanExtra("hybrid", true) ?: true
    }

    /** The `--ez regions false` switch; the region layer stays on unless the extra turns it off. */
    fun regionsAllowed(context: Context, intent: Intent?): Boolean {
        if ((context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0) return true
        return intent?.getBooleanExtra("regions", true) ?: true
    }

    /** The `--ez regioncopy false` switch; COPY ops stay on unless the extra turns them off. */
    fun regionCopyAllowed(context: Context, intent: Intent?): Boolean {
        if ((context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0) return true
        return intent?.getBooleanExtra("regioncopy", true) ?: true
    }

    /** The `--es upscale linear|catmull5` choice, or null when absent or unknown. */
    fun upscale(context: Context, intent: Intent?): String? {
        if ((context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0) return null
        return intent?.getStringExtra("upscale")?.takeIf { it == "linear" || it == "catmull5" }
    }

    /** The `--ez front false` switch; front-buffer present stays offered unless it turns it off. */
    fun frontAllowed(context: Context, intent: Intent?): Boolean {
        if ((context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0) return true
        return intent?.getBooleanExtra("front", true) ?: true
    }

    /** The `--es frontcopy damage|full` choice, or null when absent or unknown. */
    fun frontCopy(context: Context, intent: Intent?): String? {
        if ((context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0) return null
        return intent?.getStringExtra("frontcopy")?.takeIf { it == "damage" || it == "full" }
    }

    /** The `--es forceTiles 2x2` grid, or null. */
    fun forcedTiles(context: Context, intent: Intent?): Pair<Int, Int>? {
        if ((context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) == 0) return null
        val value = intent?.getStringExtra("forceTiles") ?: return null
        val parts = value.lowercase().split("x")
        if (parts.size != 2) return null
        val tilesX = parts[0].toIntOrNull() ?: return null
        val tilesY = parts[1].toIntOrNull() ?: return null
        if (tilesX < 1 || tilesY < 1) return null
        return tilesX to tilesY
    }
}
