package com.echobox.app

internal object OtaThrottle {
    private const val AUTO_OTA_THROTTLE_MS = 10 * 60 * 1000L

    fun due(lastMs: Long, nowMs: Long): Boolean =
        lastMs == 0L || nowMs < lastMs || nowMs - lastMs >= AUTO_OTA_THROTTLE_MS

    fun shouldPrompt(manual: Boolean, code: Int, lastCode: Int, showing: Boolean): Boolean =
        !showing && (manual || code > lastCode)
}
