package com.echobox.app.bridge

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.util.Base64
import android.webkit.JavascriptInterface
import android.widget.Toast
import com.echobox.app.BuildConfig
import com.echobox.app.EchoBoxApp
import com.echobox.app.MainActivity
import com.echobox.app.data.OfflineQueueEntry
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.data.ShareUploadCoordinator
import com.echobox.app.widget.EchoBoxWidgetProvider
import com.echobox.app.worker.OfflineSyncWorker
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.util.UUID

class EchoBoxJsBridge(
    private val activity: MainActivity,
    private val store: ServerConfigStore,
) {

    private val fallbackScope by lazy { CoroutineScope(SupervisorJob() + Dispatchers.IO) }

    private val ioScope: CoroutineScope
        get() = (activity.applicationContext as? EchoBoxApp)?.appScope ?: fallbackScope

    @JavascriptInterface
    fun isNative(): Boolean = true

    @JavascriptInterface
    fun getAppInfo(): String {
        if (!activity.canUseNativeBridge()) return "{}"
        val srv = store.getActiveServer()
        return JSONObject()
            .put("versionCode", BuildConfig.VERSION_CODE)
            .put("versionName", BuildConfig.VERSION_NAME)
            .put("serverUrl", srv.baseUrl)
            .put("serverName", srv.name)
            .put("biometricEnabled", store.biometricLockEnabled)
            .toString()
    }

    @JavascriptInterface
    fun setThemeMode(isDark: Boolean) {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread { activity.applySystemBarTheme(isDark) }
    }

    @JavascriptInterface
    fun downloadFile(url: String, filename: String, authToken: String) {
        if (!activity.canUseNativeBridge()) return
        activity.downloadProtectedUrl(url, filename, authToken)
    }

    @JavascriptInterface
    fun downloadBase64File(base64Data: String, filename: String, mimeType: String) {
        if (!activity.canUseNativeBridge()) return
        if (base64Data.length > 32 * 1024 * 1024) return
        ioScope.launch {
            try {
                val bytes = Base64.decode(base64Data, Base64.DEFAULT)
                activity.saveBytesToDownloads(bytes, filename, mimeType)
            } catch (_: Exception) {
                showNativeToast("保存文件失败")
            }
        }
    }

    @JavascriptInterface
    fun openNativeSettings() {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread { activity.openNativeSettingsScreen() }
    }

    @JavascriptInterface
    fun openCookieHelper(platform: String) {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread { activity.openCookieHelperScreen(platform) }
    }

    @JavascriptInterface
    fun readSummary(text: String, requestId: Int) {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread { activity.readSummary(text, requestId) }
    }

    @JavascriptInterface
    fun stopReading() {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread { activity.stopReading() }
    }

    @JavascriptInterface
    fun startVoiceRecord() = startVoiceRecordWithContext("", "")

    @JavascriptInterface
    fun startVoiceRecordWithContext(userNote: String, collectionId: String) {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread { activity.startNativeVoiceRecording(userNote, collectionId) }
    }

    @JavascriptInterface
    fun stopVoiceRecord() {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread { activity.stopAndUploadNativeVoice() }
    }

    @JavascriptInterface
    fun cancelVoiceRecord() {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread { activity.cancelNativeVoiceRecording() }
    }

    @JavascriptInterface
    fun getRecentScreenshots(): String {
        // Never block the WebView thread on thumbnails. Results arrive through the page callback.
        return activity.currentScreenshotHints()
    }

    @JavascriptInterface
    fun uploadNativeImage(uriStr: String, userNote: String) {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread { activity.confirmNativeImage(uriStr, userNote) }
    }

    @JavascriptInterface
    fun checkClipboardLink(): String = if (activity.canUseNativeBridge()) activity.peekFreshClipboardUrl() else ""

    @JavascriptInterface
    fun dismissClipboardLink(url: String) {
        if (!activity.canUseNativeBridge()) return
        val clean = url.trim()
        if (clean.isNotBlank()) {
            ioScope.launch { store.lastSeenClipboardUrl = clean }
        }
    }

    @JavascriptInterface
    fun cacheOfflineSnapshot(key: String, jsonData: String) {
        if (!activity.canUseNativeBridge()) return
        val owner = store.getActiveServer()
        ioScope.launch {
            store.saveOfflineSnapshot(key, jsonData, owner)
        }
    }

    @JavascriptInterface
    fun readOfflineSnapshot(key: String): String {
        if (!activity.canUseNativeBridge()) return ""
        return store.readOfflineSnapshot(key)
    }

    @JavascriptInterface
    fun queueOfflineIngest(payloadJson: String): Boolean {
        if (!activity.canUseNativeBridge()) return false
        val owner = store.getActiveServer()
        val saved = try {
            val j = JSONObject(payloadJson)
            val entry = OfflineQueueEntry(
                id = UUID.randomUUID().toString(),
                kind = "text",
                rawText = j.optString("raw_text", ""),
                externalMsgId = j.optString("external_msg_id", "").trim(),
                forceDuplicate = j.optBoolean("force_duplicate", false),
                appendNoteOnDuplicate = if (j.has("append_note_on_duplicate") && !j.isNull("append_note_on_duplicate")) {
                    j.optBoolean("append_note_on_duplicate")
                } else null,
                userNote = j.optString("user_note", ""),
                collectionId = j.optString("collection_id", ""),
                localFilePath = "",
                filename = "",
                mimeType = "text/plain",
                durationSec = 0.0,
                createdAtMs = System.currentTimeMillis(),
                serverId = owner.id,
            )
            if (!activity.canUseNativeBridge() || owner != store.getActiveServer()) return false
            store.enqueueAll(listOf(entry), owner)
        } catch (_: Exception) {
            false
        }
        if (!saved) return false
        val appContext = activity.applicationContext
        ioScope.launch {
            ShareUploadCoordinator.kick(appContext)
            OfflineSyncWorker.scheduleNow(appContext, replace = true)
        }
        return true
    }

    @JavascriptInterface
    fun checkAppUpdate() {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread {
            if (activity.canUseNativeBridge()) activity.checkSelfHostedOta(manual = true)
        }
    }

    @JavascriptInterface
    fun checkAppUpdateSilent() {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread {
            if (activity.canUseNativeBridge()) activity.checkSelfHostedOta(manual = false)
        }
    }

    @JavascriptInterface
    fun showNativeToast(msg: String) {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread {
            Toast.makeText(activity, msg, Toast.LENGTH_SHORT).show()
        }
    }

    @JavascriptInterface
    fun copyToClipboard(text: String) {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread {
            val cm = activity.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            cm.setPrimaryClip(ClipData.newPlainText("EchoBox", text))
        }
    }

    @JavascriptInterface
    fun openExternalUrl(url: String) {
        if (!activity.canUseNativeBridge()) return
        activity.runOnUiThread {
            runCatching {
                val u = Uri.parse(url)
                if (u.scheme == "http" || u.scheme == "https") {
                    activity.startActivity(Intent(Intent.ACTION_VIEW, u))
                }
            }
        }
    }

    @JavascriptInterface
    fun refreshWidgets() {
        if (!activity.canUseNativeBridge()) return
        val appContext = activity.applicationContext
        ioScope.launch {
            EchoBoxWidgetProvider.requestRefresh(appContext)
        }
    }

    @JavascriptInterface
    fun syncTokenFromWeb(token: String) {
        if (token.isBlank() || !activity.canUseNativeBridge()) return
        val targetServer = activity.currentActiveServerId() ?: return
        // JavaBridge already runs off the UI thread. Preserve its call order.
        activity.changeLogin(token, expectedServerId = targetServer)
    }

    @JavascriptInterface
    fun clearNativeAuth() {
        if (!activity.canUseNativeBridge()) return
        val targetServer = activity.currentActiveServerId() ?: return
        activity.changeLogin("", expectedServerId = targetServer, allowWhenNotReady = true)
    }
}
