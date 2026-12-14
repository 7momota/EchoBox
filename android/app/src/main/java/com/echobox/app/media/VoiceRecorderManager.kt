package com.echobox.app.media

import android.content.Context
import android.media.MediaRecorder
import android.os.Build
import java.io.File

class VoiceRecorderManager(private val context: Context) {

    private var recorder: MediaRecorder? = null
    private var outputFile: File? = null
    private var startTimeMs: Long = 0L

    val isRecording: Boolean
        get() = recorder != null

    fun start(): File {
        stopInternal(deleteFile = true)
        val outDir = File(context.cacheDir, "voice").apply { mkdirs() }
        val file = File(outDir, "echobox_voice_${System.currentTimeMillis()}.m4a")
        val mr = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            MediaRecorder(context)
        } else {
            @Suppress("DEPRECATION")
            MediaRecorder()
        }
        mr.setAudioSource(MediaRecorder.AudioSource.MIC)
        mr.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4)
        mr.setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
        mr.setAudioSamplingRate(16000)
        mr.setAudioEncodingBitRate(64000)
        mr.setOutputFile(file.absolutePath)
        mr.prepare()
        mr.start()

        recorder = mr
        outputFile = file
        startTimeMs = System.currentTimeMillis()
        return file
    }

    fun stop(): Pair<File, Double>? {
        val f = outputFile ?: return null
        val durSec = ((System.currentTimeMillis() - startTimeMs).coerceAtLeast(500L)) / 1000.0
        stopInternal(deleteFile = false)
        return if (f.exists() && f.length() > 256) (f to durSec) else null
    }

    fun cancel() {
        stopInternal(deleteFile = true)
    }

    private fun stopInternal(deleteFile: Boolean) {
        val mr = recorder
        recorder = null
        if (mr != null) {
            runCatching { mr.stop() }
            runCatching { mr.release() }
        }
        if (deleteFile) {
            outputFile?.let { runCatching { it.delete() } }
            outputFile = null
        }
    }
}
