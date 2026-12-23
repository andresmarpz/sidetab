package com.andresmarpz.sidetab

import android.view.View

/** What the debug-only test hooks (src/debug DebugHooks) may drive. MainActivity implements it. */
interface DebugActions {
    /** The view that receives touch; test gestures are dispatched to it. */
    fun inputView(): View
    fun showSwitchOverlay(visible: Boolean)
    /** Draws the pointer as if the stream were [divisor] times smaller than it is. */
    fun scaleCursorStream(divisor: Int)
    fun showCursorShape(hotspotX: Int, hotspotY: Int, png: ByteArray)
    /** `--ez compose false` turns off the GL tile compositor (falls back to one Surface per tile). */
    fun setComposeTiles(enabled: Boolean)
    /** `--ez usb false` skips the USB path so a cabled tablet tests Wi-Fi. */
    fun setUsbEnabled(enabled: Boolean)
    fun runCryptoBench()
    fun addManualHost(address: String, port: Int): String?
    fun pairWhenReady(key: String)
    fun activateHostNamed(wanted: String)
    fun toggleStats()
    fun showHosts()
    fun hideHosts()
    fun switchComputer(step: Int)
    fun answerPair(accept: Boolean)
    fun forgetFirstHost()
    fun repairIdentity()
    /** `--es selftest frontdup` runs the duplication self-test with no host connection (§8.1). */
    fun runFrontDup(front: Boolean, copy: String)
}
