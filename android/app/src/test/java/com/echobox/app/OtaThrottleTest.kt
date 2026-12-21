package com.echobox.app

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class OtaThrottleTest {
    @Test
    fun automaticCheckRespectsTenMinuteBoundaryAndClockRollback() {
        assertTrue(OtaThrottle.due(0L, 1L))
        assertFalse(OtaThrottle.due(1000L, 600999L))
        assertTrue(OtaThrottle.due(1000L, 601000L))
        assertTrue(OtaThrottle.due(1000L, 999L))
    }

    @Test
    fun automaticPromptRequiresNewerCodeAndManualCanReopen() {
        assertFalse(OtaThrottle.shouldPrompt(false, 9, 10, false))
        assertFalse(OtaThrottle.shouldPrompt(false, 10, 10, false))
        assertTrue(OtaThrottle.shouldPrompt(false, 11, 10, false))
        assertFalse(OtaThrottle.shouldPrompt(false, 11, 10, true))
        assertTrue(OtaThrottle.shouldPrompt(true, 10, 10, false))
    }
}
