package com.echobox.app.media

import android.app.Activity
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import java.util.Locale

/** All mutable state belongs to the main thread. Late callbacks from old requests are ignored. */
class SummaryReader(
    private val activity: Activity,
    private val onFinished: (Int, Boolean) -> Unit,
) {
    private var engine: TextToSpeech? = null
    private var ready = false
    private var closed = false
    private var activeId: Int? = null
    private var pendingText = ""

    fun start(text: String, requestId: Int) {
        stop()
        if (closed || text.isBlank() || text.length > 32000) {
            onFinished(requestId, false)
            return
        }
        activeId = requestId
        pendingText = text
        if (ready) {
            speak()
        } else if (engine == null) {
            try {
                engine = TextToSpeech(activity.applicationContext) { status ->
                    activity.runOnUiThread { onInitialized(status) }
                }
            } catch (_: RuntimeException) {
                finish(requestId, false)
            }
        }
    }

    private fun onInitialized(status: Int) {
        if (closed) return
        val tts = engine ?: return
        if (status != TextToSpeech.SUCCESS) {
            tts.shutdown()
            engine = null
            activeId?.let { finish(it, false) }
            return
        }
        tts.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
            override fun onStart(utteranceId: String) = Unit

            override fun onDone(utteranceId: String) {
                if (utteranceId.endsWith(":last")) complete(utteranceId, true)
            }

            @Deprecated("Android also forwards the two-argument callback here")
            override fun onError(utteranceId: String) = complete(utteranceId, false)

            override fun onError(utteranceId: String, errorCode: Int) = complete(utteranceId, false)

            private fun complete(utteranceId: String, success: Boolean) {
                val requestId = utteranceId.substringBefore(':').toIntOrNull() ?: return
                activity.runOnUiThread { finish(requestId, success) }
            }
        })
        ready = true
        speak()
    }

    private fun speak() {
        val id = activeId ?: return
        val tts = engine ?: return
        val language = if (pendingText.any { it in '\u4e00'..'\u9fff' }) Locale.SIMPLIFIED_CHINESE else Locale.US
        if (tts.setLanguage(language) < TextToSpeech.LANG_AVAILABLE) {
            finish(id, false)
            return
        }
        val text = pendingText
        pendingText = ""
        var offset = 0
        while (offset < text.length) {
            var end = minOf(offset + TextToSpeech.getMaxSpeechInputLength() - 1, text.length)
            if (end < text.length) {
                val boundary = text.lastIndexOfAny(charArrayOf('。', '！', '？', '\n', '.', ' '), end - 1)
                if (boundary > offset) end = boundary + 1
                if (text[end - 1].isHighSurrogate()) end--
            }
            val key = if (end == text.length) "$id:last" else "$id:$offset"
            if (tts.speak(text.substring(offset, end), TextToSpeech.QUEUE_ADD, null, key) == TextToSpeech.ERROR) {
                finish(id, false)
                return
            }
            offset = end
        }
    }

    private fun finish(id: Int, success: Boolean) {
        if (activeId != id) return
        activeId = null
        pendingText = ""
        if (!success) engine?.stop()
        onFinished(id, success)
    }

    fun stop() {
        val id = activeId ?: return
        engine?.stop()
        finish(id, true)
    }

    fun close() {
        closed = true
        stop()
        engine?.shutdown()
        engine = null
    }
}
