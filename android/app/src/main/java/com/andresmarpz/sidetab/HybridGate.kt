package com.andresmarpz.sidetab

import android.content.Context
import android.content.SharedPreferences
import android.os.Build

/**
 * Whether HELLO offers `hybrid`. A `CanvasCompositor.create` failure used to set `hybridDisabled`
 * forever, so one transient EGL failure kept a tablet on the legacy tiles + stills path for good.
 * Now hybrid is withheld only after [BUDGET] failures in a row on the same build stamp (this
 * install of the app on this OS build); a reinstall, an OS update or one session where the
 * compositor starts gives it back.
 */
internal object HybridGate {
    const val BUDGET = 3

    const val PREF_FAILURES = "hybridFailures"
    const val PREF_STAMP = "hybridFailureStamp"

    /** The pre-budget flag; read never, removed on the first write. */
    const val PREF_LEGACY_DISABLED = "hybridDisabled"

    data class State(val stamp: String?, val failures: Int)

    fun offered(state: State, stamp: String): Boolean = state.stamp != stamp || state.failures < BUDGET

    fun afterFailure(state: State, stamp: String): State =
        State(stamp, if (state.stamp == stamp) state.failures + 1 else 1)

    fun afterSuccess(stamp: String): State = State(stamp, 0)

    /** App install time plus the OS build: changes on every `adb install -r` and OS update. */
    fun stamp(context: Context): String {
        val installed = try {
            context.packageManager.getPackageInfo(context.packageName, 0).lastUpdateTime
        } catch (_: Exception) {
            0L
        }
        return "$installed:${Build.FINGERPRINT}"
    }

    fun read(prefs: SharedPreferences): State =
        State(prefs.getString(PREF_STAMP, null), prefs.getInt(PREF_FAILURES, 0))

    fun write(prefs: SharedPreferences, state: State) {
        prefs.edit()
            .putString(PREF_STAMP, state.stamp)
            .putInt(PREF_FAILURES, state.failures)
            .remove(PREF_LEGACY_DISABLED)
            .apply()
    }
}
