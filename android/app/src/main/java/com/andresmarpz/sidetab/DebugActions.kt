package com.andresmarpz.sidetab

/** What the debug-only test hooks (src/debug DebugHooks) may drive. MainActivity implements it. */
interface DebugActions {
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
