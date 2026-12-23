package com.andresmarpz.sidetab

import android.content.Context
import android.content.Intent

/**
 * Release builds ignore all debug extras on purpose: the launcher activity is exported, so any
 * app on the tablet could send them.
 */
object DebugHooks {

    fun traceFlags(context: Context, intent: Intent?): String? = null

    fun handleIntent(context: Context, intent: Intent?, initial: Boolean, actions: DebugActions) = Unit

    fun tilingOverride(context: Context, intent: Intent?): Boolean? = null

    fun hybridAllowed(context: Context, intent: Intent?): Boolean = true

    fun regionsAllowed(context: Context, intent: Intent?): Boolean = true

    fun regionCopyAllowed(context: Context, intent: Intent?): Boolean = true

    fun upscale(context: Context, intent: Intent?): String? = null

    fun frontAllowed(context: Context, intent: Intent?): Boolean = true

    fun frontCopy(context: Context, intent: Intent?): String? = null

    fun forcedTiles(context: Context, intent: Intent?): Pair<Int, Int>? = null
}
