package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** A compositor failure must not turn hybrid (and so regions) off forever. */
class HybridGateTest {

    private val build1 = "1796600000000:TCL/9317X/16"
    private val build2 = "1796700000000:TCL/9317X/16"

    @Test
    fun aFreshTabletOffersHybrid() {
        assertTrue(HybridGate.offered(HybridGate.State(null, 0), build1))
    }

    @Test
    fun oneTransientFailureKeepsHybridOnTheNextSession() {
        val after = HybridGate.afterFailure(HybridGate.State(null, 0), build1)
        assertEquals(HybridGate.State(build1, 1), after)
        assertTrue(HybridGate.offered(after, build1))
    }

    @Test
    fun theBudgetOfFailuresInARowWithholdsHybridOnThatBuild() {
        var state = HybridGate.State(null, 0)
        repeat(HybridGate.BUDGET - 1) {
            state = HybridGate.afterFailure(state, build1)
            assertTrue(HybridGate.offered(state, build1))
        }
        state = HybridGate.afterFailure(state, build1)
        assertEquals(HybridGate.BUDGET, state.failures)
        assertFalse(HybridGate.offered(state, build1))
    }

    @Test
    fun aNewBuildRetriesAfterTheBudgetRanOut() {
        val exhausted = HybridGate.State(build1, HybridGate.BUDGET)
        assertTrue(HybridGate.offered(exhausted, build2))
        // A failure on the new build starts its own count.
        assertEquals(HybridGate.State(build2, 1), HybridGate.afterFailure(exhausted, build2))
    }

    @Test
    fun aCompositorThatStartsClearsTheCount() {
        val failing = HybridGate.State(build1, HybridGate.BUDGET - 1)
        val ok = HybridGate.afterSuccess(build1)
        assertEquals(0, ok.failures)
        assertTrue(HybridGate.offered(HybridGate.afterFailure(ok, build1), build1))
        assertTrue(HybridGate.offered(failing, build1))
    }
}
