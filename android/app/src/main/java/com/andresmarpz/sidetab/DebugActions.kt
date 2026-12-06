package com.andresmarpz.sidetab

/** What the debug-only test hooks (src/debug DebugHooks) may drive. MainActivity implements it. */
interface DebugActions {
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
}
