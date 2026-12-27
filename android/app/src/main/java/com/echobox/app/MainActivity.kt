package com.echobox.app

import android.Manifest
import android.annotation.SuppressLint
import android.content.ClipboardManager
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.MediaStore
import android.provider.OpenableColumns
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.DownloadListener
import android.webkit.PermissionRequest
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.ProgressBar
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.biometric.BiometricManager
import androidx.biometric.BiometricPrompt
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.lifecycleScope
import com.echobox.app.bridge.EchoBoxJsBridge
import com.echobox.app.data.EchoBoxApiClient
import com.echobox.app.data.OfflineQueueEntry
import com.echobox.app.data.OtaReleaseInfo
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.data.ServerProfile
import com.echobox.app.data.ServerTrust
import com.echobox.app.data.ShareUploadCoordinator
import android.webkit.WebResourceResponse
import com.echobox.app.media.RecentScreenshotsHelper
import com.echobox.app.media.SummaryReader
import com.echobox.app.media.VoiceRecorderManager
import com.echobox.app.worker.OfflineSyncWorker
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.util.Locale
import java.util.UUID

class MainActivity : AppCompatActivity() {

    private lateinit var store: ServerConfigStore
    private lateinit var api: EchoBoxApiClient
    private lateinit var webView: WebView
    private lateinit var progressBar: ProgressBar
    private lateinit var lockOverlay: View
    private lateinit var offlinePanel: OfflinePanel
    private lateinit var voiceRecorder: VoiceRecorderManager
    private var voiceServerProfile: ServerProfile? = null
    private var voiceUserNote: String = ""
    private var voiceCollectionId: String = ""
    private var pendingMicOwner: ServerProfile? = null
    private var stoppingVoice = false
    private val authLock = Any()

    private val summaryReader = SummaryReader(this) { requestId, success ->
        evalWebJs("window.onSummaryReadEnd?.($requestId, $success)")
    }

    private var fileChooserCallback: ValueCallback<Array<Uri>>? = null
    private var lastBackPressMs: Long = 0L
    @Volatile private var isUnlocked: Boolean = false
    @Volatile private var pageReady: Boolean = false
    private var unlockOnReturn = false
    private var failedMainFrame = false
    private var readingOffline = false
    private var navigationId = 0L
    @Volatile private var recentShots = "[]"
    private var refreshingShots = false
    private var initialLoad = true
    private var pendingOtaCheck = false
    @Volatile private var lastAutoOtaCheckMs: Long = 0L
    private var lastPromptedOtaCode: Int = 0
    private var otaDialogShowing: Boolean = false
    @Volatile private var activeProfile: ServerProfile? = null
    private var pendingTab: String? = null
    private var pendingItemId: String? = null
    @Volatile private var activeServerUrl: String = ""
    private var networkCallback: ConnectivityManager.NetworkCallback? = null
    private val activeDialogs = mutableListOf<AlertDialog>()

    private val fileChooserLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val cb = fileChooserCallback
        fileChooserCallback = null
        if (cb == null) return@registerForActivityResult
        val uris = WebChromeClient.FileChooserParams.parseResult(result.resultCode, result.data)
        cb.onReceiveValue(uris)
    }

    private val settingsLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK) {
            pendingOtaCheck = result.data?.getBooleanExtra("check_ota", false) == true
            if (store.biometricLockEnabled) {
                window.addFlags(android.view.WindowManager.LayoutParams.FLAG_SECURE)
            } else {
                window.clearFlags(android.view.WindowManager.LayoutParams.FLAG_SECURE)
            }
            if (isUnlocked) {
                if (store.getActiveServer() != activeProfile) loadActiveServer() else refreshHintSettings()
                checkPendingOta()
            }
        }
    }

    private val cookieLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK) {
            val platform = result.data?.getStringExtra(CookieLoginActivity.EXTRA_PLATFORM).orEmpty()
            evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onCookiesSynced(${JSONObject.quote(platform)})")
        }
    }

    private val micPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        val requestedBy = pendingMicOwner
        pendingMicOwner = null
        if (requestedBy == null) return@registerForActivityResult
        if (!canUseNativeBridge() || requestedBy != activeProfile) {
            clearVoiceContext()
            return@registerForActivityResult
        }
        if (granted) {
            startNativeVoiceRecording(voiceUserNote, voiceCollectionId)
        } else {
            clearVoiceContext()
            Toast.makeText(this, "需要麦克风权限才能使用语音速记", Toast.LENGTH_SHORT).show()
            evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onVoiceRecordResult(${JSONObject.quote(JSONObject().put("ok", false).put("error", "未授予麦克风权限").toString())})")
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        store = ServerConfigStore.getInstance(this)
        api = EchoBoxApiClient(store)
        voiceRecorder = VoiceRecorderManager(this)

        webView = findViewById(R.id.webView)
        progressBar = findViewById(R.id.progressBar)
        lockOverlay = findViewById(R.id.lockOverlay)
        offlinePanel = OfflinePanel(findViewById(R.id.offlineOverlay),
            retry = { if (isUnlocked) loadActiveServer() },
            read = { if (isUnlocked) showEmbeddedOfflineReader() },
            settings = { if (isUnlocked) openNativeSettingsScreen() })
        findViewById<Button>(R.id.btnUnlock).setOnClickListener { showBiometricPrompt() }

        if (!store.storageAvailable) {
            Toast.makeText(this, "系统安全存储暂不可用，原配置已保留。解锁设备后请重试。", Toast.LENGTH_LONG).show()
            finish()
            return
        }
        store.pinExistingQueue()
        store.pinLegacyCache()
        lifecycleScope.launch(Dispatchers.IO) {
            store.migrateLegacyCache()
            pruneOtaCache()
        }
        captureIntentExtras(intent)
        setupWebView()
        setupBackNavigation()
        registerNetworkMonitor()

        if (store.biometricLockEnabled) {
            window.addFlags(android.view.WindowManager.LayoutParams.FLAG_SECURE)
            lockOverlay.bringToFront()
            lockOverlay.visibility = View.VISIBLE
            showBiometricPrompt()
        } else {
            unlockAndLoad()
        }
    }

    private fun unlockAndLoad() {
        isUnlocked = true
        lockOverlay.visibility = View.GONE
        if (initialLoad) {
            initialLoad = false
            loadActiveServer()
            checkSelfHostedOta(manual = false)
        } else if (!pageReady || activeProfile != store.getActiveServer()) {
            loadActiveServer()
        } else {
            injectNativeAuthAndRefresh()
            refreshHintSettings()
            dispatchPendingDeepLinks()
        }
        checkPendingOta()
        // A biometric unlock may complete after onStart.
        checkAutoOtaThrottled()
    }

    private fun checkPendingOta() {
        if (pendingOtaCheck && isUnlocked) {
            pendingOtaCheck = false
            checkSelfHostedOta(true)
        }
    }

    override fun onStart() {
        super.onStart()
        if (unlockOnReturn) {
            unlockOnReturn = false
            if (store.biometricLockEnabled) showBiometricPrompt() else unlockAndLoad()
        }
        if (isUnlocked && !initialLoad) checkAutoOtaThrottled()
    }

    override fun onResume() {
        super.onResume()
        if (canUseNativeBridge()) {
            evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onNativeForeground && window.EchoBoxWeb.onNativeForeground()")
        }
    }

    fun canUseNativeBridge(): Boolean = synchronized(authLock) {
        pageReady && isUnlocked && ServerTrust.valid(activeServerUrl) &&
            store.getActiveServer() == activeProfile
    }

    fun currentActiveServerId(): String? = activeProfile?.id

    fun changeLogin(token: String, expectedServerId: String? = null, allowWhenNotReady: Boolean = false) {
        synchronized(authLock) {
            val authorizedLogout = allowWhenNotReady && token.isBlank() && expectedServerId != null
            if (!authorizedLogout && !canUseNativeBridge()) return
            val owner = activeProfile ?: return
            if (expectedServerId != null && owner.id != expectedServerId) return
            if (!store.updateActiveToken(owner, token)) return
            val updated = owner.copy(accessToken = token.trim())
            activeProfile = updated
            recentShots = "[]"
            if (updated.accessToken.isBlank()) {
                androidx.core.app.NotificationManagerCompat.from(this).cancelAll()
                webView.post {
                    if (!isDestroyed) {
                        webView.clearCache(true)
                        webView.clearHistory()
                    }
                }
            } else {
                store.resumeAuthorized(updated)
                ShareUploadCoordinator.kick(applicationContext)
            }
            com.echobox.app.widget.EchoBoxWidgetProvider.requestRefresh(applicationContext)
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        captureIntentExtras(intent)
        if (canUseNativeBridge()) dispatchPendingDeepLinks()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus && canUseNativeBridge()) {
            val freshUrl = peekFreshClipboardUrl()
            if (freshUrl.isNotBlank()) {
                evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onClipboardDetected(${JSONObject.quote(freshUrl)})")
            }
            pushRecentScreenshotsAsync()
        }
    }

    fun readSummary(text: String, requestId: Int) {
        if (isUnlocked && pageReady && lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.RESUMED)) {
            summaryReader.start(text, requestId)
        } else {
            evalWebJs("window.onSummaryReadEnd?.($requestId, false)")
        }
    }

    fun stopReading() = summaryReader.stop()

    override fun onStop() {
        stopReading()
        if (isUnlocked && !isChangingConfigurations && store.biometricLockEnabled) {
            isUnlocked = false
            if (readingOffline) {
                readingOffline = false
                offlinePanel.clear()
            }
            unlockOnReturn = true
            lockOverlay.bringToFront()
            lockOverlay.visibility = View.VISIBLE
            window.addFlags(android.view.WindowManager.LayoutParams.FLAG_SECURE)
        }
        super.onStop()
    }

    override fun onDestroy() {
        activeDialogs.toList().forEach { runCatching { it.dismiss() } }
        activeDialogs.clear()
        summaryReader.close()
        voiceRecorder.cancel()
        networkCallback?.let { cb ->
            runCatching {
                val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
                cm.unregisterNetworkCallback(cb)
            }
        }
        networkCallback = null
        if (::webView.isInitialized) {
            runCatching {
                webView.removeJavascriptInterface("EchoBoxNative")
                webView.stopLoading()
                webView.webChromeClient = null
                webView.webViewClient = WebViewClient()
                (webView.parent as? ViewGroup)?.removeView(webView)
                webView.removeAllViews()
                webView.destroy()
            }
        }
        super.onDestroy()
    }

    private fun captureIntentExtras(i: Intent?) {
        i?.getStringExtra(EXTRA_TAB)?.takeIf { it.isNotBlank() }?.let { pendingTab = it }
        i?.getStringExtra(EXTRA_ITEM_ID)?.takeIf { it.isNotBlank() }?.let { pendingItemId = it }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupWebView() {
        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        cm.setAcceptThirdPartyCookies(webView, false)

        with(webView.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            mediaPlaybackRequiresUserGesture = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            cacheMode = WebSettings.LOAD_DEFAULT
            useWideViewPort = true
            loadWithOverviewMode = true
            userAgentString = "$userAgentString EchoBoxAndroid/${BuildConfig.VERSION_NAME}"
        }

        webView.addJavascriptInterface(EchoBoxJsBridge(this, store), "EchoBoxNative")

        webView.setDownloadListener(DownloadListener { url, _, contentDisposition, _, _ ->
            val fname = android.webkit.URLUtil.guessFileName(url, contentDisposition, null)
            if (canUseNativeBridge() && ServerTrust.sameOrigin(activeServerUrl, url)) {
                downloadProtectedUrl(url, fname, store.getActiveServer().accessToken)
            }
        })

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val target = request.url ?: return true
                if (!request.isForMainFrame) return true
                if (ServerTrust.isHome(activeServerUrl, target.toString())) return false
                if (request.hasGesture() && target.scheme in setOf("http", "https")) {
                    runCatching { startActivity(Intent(Intent.ACTION_VIEW, target)) }
                }
                return true
            }

            override fun onPageStarted(view: WebView, url: String, icon: android.graphics.Bitmap?) {
                pageReady = false
                navigationId++
                failedMainFrame = false
                super.onPageStarted(view, url, icon)
            }

            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                val target = request.url.toString()
                if (ServerTrust.sameOrigin(activeServerUrl, target) &&
                    (!request.isForMainFrame || ServerTrust.isHome(activeServerUrl, target))) return null
                return WebResourceResponse("text/plain", "utf-8", 403, "Blocked", emptyMap(),
                    java.io.ByteArrayInputStream(ByteArray(0)))
            }

            override fun onPageFinished(view: WebView, url: String) {
                super.onPageFinished(view, url)
                if (failedMainFrame || readingOffline || !isUnlocked ||
                    !ServerTrust.isHome(activeServerUrl, url) ||
                    !ServerTrust.isHome(activeServerUrl, view.url.orEmpty())) return
                val nav = navigationId
                val profile = activeProfile
                // Android also fires onPageFinished on an error document. Never inject credentials there.
                view.evaluateJavascript("!!window.EchoBoxWeb && typeof window.EchoBoxWeb.applyNativeAuth === 'function'") { ok ->
                    if (nav != navigationId || failedMainFrame || readingOffline || !isUnlocked ||
                        isFinishing || isDestroyed || activeProfile != profile ||
                        store.getActiveServer() != profile || !ServerTrust.isHome(activeServerUrl, view.url.orEmpty()))
                        return@evaluateJavascript
                    if (ok != "true") {
                        showNetworkFallback()
                        return@evaluateJavascript
                    }
                    pageReady = true
                    webView.visibility = View.VISIBLE
                    offlinePanel.clear()
                    injectNativeAuthAndRefresh()
                    dispatchPendingDeepLinks()
                    pushRecentScreenshotsAsync()
                    lifecycleScope.launch(Dispatchers.IO) { CookieManager.getInstance().flush() }
                }
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (request.isForMainFrame && !readingOffline &&
                    ServerTrust.isHome(activeServerUrl, request.url.toString())) showNetworkFallback()
            }

            override fun onReceivedHttpError(view: WebView, request: WebResourceRequest, error: WebResourceResponse) {
                if (request.isForMainFrame && !readingOffline &&
                    ServerTrust.isHome(activeServerUrl, request.url.toString())) showNetworkFallback()
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView?, newProgress: Int) {
                progressBar.progress = newProgress
                progressBar.visibility = if (newProgress in 1..99) View.VISIBLE else View.GONE
            }

            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?,
            ): Boolean {
                if (!canUseNativeBridge()) return false
                fileChooserCallback?.onReceiveValue(null)
                fileChooserCallback = filePathCallback
                val intent = runCatching { fileChooserParams?.createIntent() }.getOrNull()
                    ?: Intent(Intent.ACTION_GET_CONTENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "*/*"
                    }
                return try {
                    fileChooserLauncher.launch(intent)
                    true
                } catch (_: Exception) {
                    fileChooserCallback = null
                    false
                }
            }

            override fun onPermissionRequest(request: PermissionRequest?) {
                if (request == null) return
                if (!canUseNativeBridge() || !ServerTrust.sameOrigin(activeServerUrl, request.origin.toString())) {
                    request.deny()
                    return
                }
                val wantsAudio = request.resources.contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE)
                if (wantsAudio && ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                    request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
                } else {
                    request.deny()
                }
            }
        }
    }

    private fun showNetworkFallback() {
        pageReady = false
        failedMainFrame = true
        webView.visibility = View.INVISIBLE
        progressBar.visibility = View.GONE
        offlinePanel.connection()
    }

    private fun loadActiveServer() {
        stopReading()
        navigationId++
        offlinePanel.clear()
        failedMainFrame = false
        readingOffline = false
        recentShots = "[]"
        val srv = store.getActiveServer()
        pageReady = false
        if (activeProfile != null && activeProfile != srv) {
            webView.stopLoading()
            webView.visibility = View.INVISIBLE
            webView.clearHistory()
            webView.clearCache(true)
        }
        activeProfile = srv
        activeServerUrl = srv.baseUrl
        if (!isUnlocked) return
        if (ServerTrust.isPlaceholder(srv.baseUrl)) {
            pageReady = false
            failedMainFrame = true
            webView.visibility = View.INVISIBLE
            progressBar.visibility = View.GONE
            offlinePanel.setup()
            return
        }
        if (!ServerTrust.valid(srv.baseUrl)) {
            showNetworkFallback()
            Toast.makeText(this, "本服务器需要 HTTPS，请在设置中确认地址。原配置仍保留。", Toast.LENGTH_LONG).show()
            return
        }
        webView.loadUrl("${srv.baseUrl}/", mapOf("Cache-Control" to "no-cache"))
    }

    private fun injectNativeAuthAndRefresh() {
        if (!canUseNativeBridge() || !ServerTrust.isHome(activeServerUrl, webView.url.orEmpty())) return
        val tok = store.getActiveServer().accessToken
        if (tok.isNotBlank()) {
            evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.applyNativeAuth(${JSONObject.quote(tok)})")
        } else {
            evalWebJs("typeof initNativeBridgeUi === 'function' && initNativeBridgeUi()")
        }
    }

    private fun dispatchPendingDeepLinks() {
        val iid = pendingItemId
        val tab = pendingTab
        pendingItemId = null
        pendingTab = null
        val js = when {
            !iid.isNullOrBlank() -> "window.EchoBoxWeb && window.EchoBoxWeb.openItemDetail(${JSONObject.quote(iid)})"
            !tab.isNullOrBlank() -> "window.EchoBoxWeb && window.EchoBoxWeb.openTab(${JSONObject.quote(tab)})"
            else -> return
        }
        if (pageReady) {
            evalWebJs(js)
        } else {
            webView.postDelayed({ evalWebJs(js) }, 30L)
        }
    }

    // 3-Level Physical Back Button Interception
    private fun setupBackNavigation() {
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (readingOffline && isUnlocked) {
                    readingOffline = false
                    showNetworkFallback()
                    return
                }
                if (!pageReady || !isUnlocked) {
                    handleDoubleBackExit()
                    return
                }
                webView.evaluateJavascript("window.EchoBoxWeb ? Boolean(window.EchoBoxWeb.handleBackPress()) : false") { res ->
                    val handledByWeb = res?.trim() == "true"
                    if (!handledByWeb) {
                        if (webView.canGoBack()) {
                            webView.goBack()
                        } else {
                            handleDoubleBackExit()
                        }
                    }
                }
            }
        })
    }

    private fun handleDoubleBackExit() {
        val now = System.currentTimeMillis()
        if (now - lastBackPressMs < 2000L) {
            finish()
        } else {
            lastBackPressMs = now
            Toast.makeText(this, "再按一次返回键退出 EchoBox", Toast.LENGTH_SHORT).show()
        }
    }

    private fun showBiometricPrompt() {
        val bm = BiometricManager.from(this)
        val authenticators = BiometricManager.Authenticators.BIOMETRIC_WEAK or BiometricManager.Authenticators.DEVICE_CREDENTIAL
        if (bm.canAuthenticate(authenticators) != BiometricManager.BIOMETRIC_SUCCESS) {
            Toast.makeText(this, "应用锁已开启，请先恢复系统解锁方式再试。", Toast.LENGTH_LONG).show()
            return
        }
        val prompt = BiometricPrompt(
            this,
            ContextCompat.getMainExecutor(this),
            object : BiometricPrompt.AuthenticationCallback() {
                override fun onAuthenticationSucceeded(result: BiometricPrompt.AuthenticationResult) {
                    unlockAndLoad()
                }

                override fun onAuthenticationError(errorCode: Int, errString: CharSequence) {
                    Toast.makeText(this@MainActivity, "验证未完成：$errString", Toast.LENGTH_SHORT).show()
                }
            },
        )
        val info = BiometricPrompt.PromptInfo.Builder()
            .setTitle("解锁 EchoBox")
            .setSubtitle("保护你的私人 AI 情报箱")
            .setAllowedAuthenticators(authenticators)
            .build()
        prompt.authenticate(info)
    }

    fun applySystemBarTheme(isDark: Boolean) {
        val bg = if (isDark) Color.parseColor("#131314") else Color.parseColor("#FFFFFF")
        val navBg = if (isDark) Color.parseColor("#1E1F20") else Color.parseColor("#F0F4F9")
        window.statusBarColor = bg
        window.navigationBarColor = navBg
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = !isDark
        controller.isAppearanceLightNavigationBars = !isDark
    }

    fun peekFreshClipboardUrl(): String {
        if (!canUseNativeBridge() || !store.clipboardHintsEnabled || activeProfile?.accessToken.isNullOrBlank()) return ""
        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        val clip = runCatching { cm.primaryClip }.getOrNull() ?: return ""
        if (clip.itemCount <= 0) return ""
        val txt = clip.getItemAt(0).text?.toString()?.take(16384)?.trim().orEmpty()
        val m = CLIPBOARD_URL_REGEX.find(txt)
        val found = m?.value?.trimEnd('.', ',', ';', '!', '?').orEmpty()
        if (found.isBlank() || found == store.lastSeenClipboardUrl) return ""
        val srvHost = runCatching { Uri.parse(activeServerUrl).host.orEmpty() }.getOrDefault("")
        val clipHost = runCatching { Uri.parse(found).host.orEmpty() }.getOrDefault("")
        if (srvHost.isNotEmpty() && srvHost.equals(clipHost, ignoreCase = true)) return ""
        return found
    }

    fun currentScreenshotHints(): String =
        if (canUseNativeBridge() && store.screenshotHintsEnabled && RecentScreenshotsHelper.hasMediaPermission(this)) recentShots else "[]"

    private fun refreshHintSettings() {
        if (!canUseNativeBridge()) return
        if (!store.clipboardHintsEnabled) evalWebJs("window.EchoBoxWeb?.clearClipboardHint?.()")
        if (!store.screenshotHintsEnabled || !RecentScreenshotsHelper.hasMediaPermission(this)) {
            recentShots = "[]"
            evalWebJs("window.EchoBoxWeb?.onRecentScreenshotsLoaded?.([])")
        } else pushRecentScreenshotsAsync()
    }

    private fun pushRecentScreenshotsAsync() {
        val owner = activeProfile ?: return
        if (!canUseNativeBridge() || owner.accessToken.isBlank() || refreshingShots ||
            !store.screenshotHintsEnabled || !RecentScreenshotsHelper.hasMediaPermission(this)) return
        refreshingShots = true
        lifecycleScope.launch {
            try {
                val json = withContext(Dispatchers.IO) {
                    RecentScreenshotsHelper.queryRecentScreenshotsJson(this@MainActivity, limit = 3)
                }
                if (!canUseNativeBridge() || owner != activeProfile || !store.screenshotHintsEnabled) return@launch
                recentShots = json
                evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onRecentScreenshotsLoaded(${JSONObject.quote(json)})")
            } finally {
                refreshingShots = false
            }
        }
    }

    private fun clearVoiceContext() {
        voiceUserNote = ""
        voiceCollectionId = ""
    }

    fun startNativeVoiceRecording(userNote: String = "", collectionId: String = "") {
        if (!canUseNativeBridge() || stoppingVoice || voiceServerProfile != null || pendingMicOwner != null) return
        val owner = activeProfile ?: return
        voiceUserNote = userNote.trim()
        voiceCollectionId = collectionId.trim()
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            pendingMicOwner = owner
            micPermLauncher.launch(Manifest.permission.RECORD_AUDIO)
            return
        }
        try {
            voiceRecorder.start()
            voiceServerProfile = owner
        } catch (e: Exception) {
            clearVoiceContext()
            val err = JSONObject().put("ok", false).put("error", "录音启动失败：${e.message}").toString()
            evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onVoiceRecordResult(${JSONObject.quote(err)})")
        }
    }

    fun stopAndUploadNativeVoice() {
        if (stoppingVoice) return
        val owner = voiceServerProfile ?: store.getActiveServer()
        val note = voiceUserNote
        val colId = voiceCollectionId
        clearVoiceContext()
        voiceServerProfile = null
        stoppingVoice = true
        lifecycleScope.launch(Dispatchers.IO) {
            val rec = try {
                voiceRecorder.stop()
            } finally {
                withContext(Dispatchers.Main) { stoppingVoice = false }
            }
            if (rec == null) {
                val err = JSONObject().put("ok", false).put("error", "录音太短，已取消").toString()
                withContext(Dispatchers.Main) {
                    evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onVoiceRecordResult(${JSONObject.quote(err)})")
                }
                return@launch
            }
            val (file, durSec) = rec
            val entryId = UUID.randomUUID().toString()
            val res = EchoBoxApiClient(store, owner).ingestVoiceFile(
                file = file,
                durationSec = durSec,
                userNote = note,
                collectionId = colId,
                externalMsgId = "android_share:$entryId",
            )
            if (res.ok) {
                runCatching { file.delete() }
                val okJson = JSONObject().put("ok", true).put("item_id", res.itemId).toString()
                withContext(Dispatchers.Main) {
                    evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onVoiceRecordResult(${JSONObject.quote(okJson)})")
                }
            } else {
                val queuedFile = File(store.offlineQueueDir, "$entryId.m4a")
                val saved = runCatching {
                    file.copyTo(queuedFile)
                    check(queuedFile.length() > 0L && queuedFile.length() == file.length())
                    store.enqueueAll(
                        listOf(
                            OfflineQueueEntry(
                                id = entryId,
                                kind = "voice",
                                rawText = "",
                                userNote = note,
                                collectionId = colId,
                                serverId = owner.id,
                                localFilePath = queuedFile.absolutePath,
                                filename = queuedFile.name,
                                mimeType = "audio/mp4",
                                durationSec = durSec,
                                createdAtMs = System.currentTimeMillis(),
                            )
                        ),
                        owner,
                    )
                }.getOrDefault(false)
                if (saved) {
                    runCatching { file.delete() }
                    OfflineSyncWorker.scheduleNow(applicationContext, replace = true)
                } else {
                    runCatching { queuedFile.delete() }
                    android.util.Log.w("EchoBox", "Voice queue save failed, original recording retained")
                }
                val errText = if (saved) "网络异常，录音已加入离线续传队列" else "录音暂存失败，已保留原录音"
                val qJson = JSONObject().put("ok", false).put("error", errText).toString()
                withContext(Dispatchers.Main) {
                    evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onVoiceRecordResult(${JSONObject.quote(qJson)})")
                }
            }
        }
    }

    fun cancelNativeVoiceRecording() {
        clearVoiceContext()
        pendingMicOwner = null
        if (stoppingVoice) return
        voiceServerProfile = null
        voiceRecorder.cancel()
    }

    fun confirmNativeImage(uriStr: String, userNote: String) {
        if (!canUseNativeBridge() || isFinishing || isDestroyed) return
        val owner = activeProfile ?: return
        val list = runCatching { JSONArray(currentScreenshotHints()) }.getOrNull() ?: return
        if ((0 until list.length()).none { list.optJSONObject(it)?.optString("uri") == uriStr }) return
        showTrackedDialog(
            AlertDialog.Builder(this)
                .setTitle("发送选中的截图？")
                .setMessage("截图和备注将上传到 ${owner.baseUrl}，并由该服务器配置的模型处理。")
                .setNegativeButton("取消", null)
                .setPositiveButton("发送") { _, _ ->
                    if (canUseNativeBridge() && activeProfile == owner && store.screenshotHintsEnabled)
                        uploadNativeImageUri(uriStr, userNote, owner)
                }
        )
    }

    private fun uploadNativeImageUri(uriStr: String, userNote: String, owner: com.echobox.app.data.ServerProfile) {
        lifecycleScope.launch(Dispatchers.IO) {
            val uri = runCatching { Uri.parse(uriStr) }.getOrNull()
            if (uri == null || uri.scheme != "content" || uri.authority != "media" ||
                !uri.path.orEmpty().matches(Regex("/external/images/media/[0-9]+"))) return@launch
            val tmpFile = runCatching { File.createTempFile("echobox-image-", ".tmp", cacheDir) }.getOrNull() ?: return@launch
            try {
                val filename = queryDisplayName(uri) ?: "screenshot_${System.currentTimeMillis()}.png"
                val mime = contentResolver.getType(uri)?.takeIf { it.startsWith("image/") } ?: "image/png"
                requireNotNull(contentResolver.openInputStream(uri)) { "无法读取截图" }.use { inp ->
                    FileOutputStream(tmpFile).use { out ->
                        val buf = ByteArray(64 * 1024)
                        var count = 0
                        while (true) {
                            val n = inp.read(buf)
                            if (n < 0) break
                            count += n
                            require(count <= 20 * 1024 * 1024) { "截图超过 20 MB" }
                            out.write(buf, 0, n)
                        }
                        require(count > 0) { "截图为空" }
                    }
                }
                if (store.getActiveServer() != owner || !isUnlocked) return@launch
                val res = EchoBoxApiClient(store, owner).ingestMediaFile(tmpFile, filename, mime, userNote = userNote, connector = "android_screenshot")
                val payload = JSONObject().put("ok", res.ok).put("item_id", res.itemId).put("error", res.error).toString()
                withContext(Dispatchers.Main) {
                    if (owner != activeProfile) return@withContext
                    evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onNativeUploadDone(${JSONObject.quote(payload)})")
                }
            } catch (e: Exception) {
                val payload = JSONObject().put("ok", false).put("error", e.message ?: "上传截图失败").toString()
                withContext(Dispatchers.Main) {
                    if (owner != activeProfile) return@withContext
                    evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onNativeUploadDone(${JSONObject.quote(payload)})")
                }
            } finally {
                runCatching { tmpFile.delete() }
            }
        }
    }

    fun downloadProtectedUrl(url: String, filename: String, authToken: String) {
        if (!canUseNativeBridge()) return
        val owner = activeProfile ?: return
        lifecycleScope.launch(Dispatchers.IO) {
            val (_, msg) = EchoBoxApiClient(store, owner).downloadFileToDownloads(applicationContext, url, filename, authToken)
            withContext(Dispatchers.Main) {
                Toast.makeText(this@MainActivity, msg, Toast.LENGTH_LONG).show()
            }
        }
    }

    fun saveBytesToDownloads(bytes: ByteArray, rawFilename: String, mimeType: String) {
        lifecycleScope.launch(Dispatchers.IO) {
            val safeName = rawFilename.replace(Regex("[\\\\/:*?\"<>|]"), "_").trim().ifEmpty { "echobox_export.bin" }
            val msg = try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    val values = ContentValues().apply {
                        put(MediaStore.Downloads.DISPLAY_NAME, safeName)
                        put(MediaStore.Downloads.MIME_TYPE, mimeType.ifBlank { "application/octet-stream" })
                        put(MediaStore.Downloads.RELATIVE_PATH, "${Environment.DIRECTORY_DOWNLOADS}/EchoBox")
                    }
                    val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                    if (uri != null) {
                        contentResolver.openOutputStream(uri)?.use { it.write(bytes) }
                        "已保存到 Download/EchoBox/$safeName"
                    } else "保存失败"
                } else {
                    @Suppress("DEPRECATION")
                    val dir = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "EchoBox").apply { mkdirs() }
                    File(dir, safeName).writeBytes(bytes)
                    "已保存到 Download/EchoBox/$safeName"
                }
            } catch (e: Exception) {
                "保存失败：${e.message}"
            }
            withContext(Dispatchers.Main) { Toast.makeText(this@MainActivity, msg, Toast.LENGTH_LONG).show() }
        }
    }

    fun openNativeSettingsScreen() {
        settingsLauncher.launch(Intent(this, NativeSettingsActivity::class.java))
    }

    fun openCookieHelperScreen(platform: String) {
        val intent = Intent(this, CookieLoginActivity::class.java).apply {
            putExtra(CookieLoginActivity.EXTRA_PLATFORM, platform)
        }
        cookieLauncher.launch(intent)
    }

    private fun checkAutoOtaThrottled(nowMs: Long = System.currentTimeMillis()) {
        if (OtaThrottle.due(lastAutoOtaCheckMs, nowMs)) checkSelfHostedOta(manual = false)
    }

    fun checkSelfHostedOta(manual: Boolean) {
        if (!isUnlocked) {
            pendingOtaCheck = pendingOtaCheck || manual
            return
        }
        val owner = store.getActiveServer()
        if (ServerTrust.isPlaceholder(owner.baseUrl)) {
            if (manual) Toast.makeText(this, "请先在设置中配置你的自托管 HTTPS 服务器", Toast.LENGTH_SHORT).show()
            return
        }
        if (owner.accessToken.isBlank()) {
            if (manual) Toast.makeText(this, "请先登录再检查更新", Toast.LENGTH_SHORT).show()
            return
        }
        if (!manual) lastAutoOtaCheckMs = System.currentTimeMillis()
        lifecycleScope.launch(Dispatchers.IO) {
            val info = api.checkOtaVersion(BuildConfig.VERSION_CODE)
            withContext(Dispatchers.Main) {
                if (!isUnlocked || owner != store.getActiveServer()) {
                    pendingOtaCheck = pendingOtaCheck || manual
                    return@withContext
                }
                if (info == null) {
                    if (manual) Toast.makeText(this@MainActivity, "检查更新失败，请检查网络连接", Toast.LENGTH_SHORT).show()
                    return@withContext
                }
                if (info.hasRelease && info.hasUpdate) {
                    if (OtaThrottle.shouldPrompt(manual, info.versionCode, lastPromptedOtaCode, otaDialogShowing)) {
                        showOtaDialog(info)
                    }
                } else if (manual) {
                    Toast.makeText(this@MainActivity, "当前已是最新版本 (v${BuildConfig.VERSION_NAME})", Toast.LENGTH_SHORT).show()
                }
            }
        }
    }

    private fun showOtaDialog(info: OtaReleaseInfo) {
        if (!isUnlocked || isFinishing || isDestroyed || info.serverId != store.getActiveServer().id) return
        lastPromptedOtaCode = maxOf(lastPromptedOtaCode, info.versionCode)
        otaDialogShowing = true
        val sizeMb = String.format(Locale.US, "%.1f MB", info.sizeBytes / 1048576.0)
        val msg = "发现新版 EchoBox v${info.versionName}（$sizeMb）\n\n${info.changelog.ifBlank { "包含最新稳定性与功能优化。" }}"
        showTrackedDialog(
            AlertDialog.Builder(this)
                .setTitle("🚀 发现新版本")
                .setMessage(msg)
                .setCancelable(!info.forceUpdate)
                .setPositiveButton("立即下载安装") { _, _ -> downloadAndInstallOta(info) }
                .apply { if (!info.forceUpdate) setNegativeButton("稍后再说", null) },
            onDismiss = { otaDialogShowing = false },
        )
    }

    private fun downloadAndInstallOta(info: OtaReleaseInfo) {
        Toast.makeText(this, "正在从你的服务器下载新版 APK...", Toast.LENGTH_LONG).show()
        lifecycleScope.launch(Dispatchers.IO) {
            val otaDir = File(cacheDir, "ota")
            val apkFile = File(otaDir, "echobox_v${info.versionCode}.apk")
            pruneOtaCache(keepFileName = apkFile.name)
            val ok = api.downloadOtaApk(this@MainActivity, info, apkFile)
            pruneOtaCache(keepFileName = if (ok) apkFile.name else null)
            withContext(Dispatchers.Main) {
                if (!isUnlocked || info.serverId != store.getActiveServer().id) return@withContext
                if (!ok) {
                    Toast.makeText(this@MainActivity, "更新未通过下载、版本或签名校验，已停止安装", Toast.LENGTH_LONG).show()
                    return@withContext
                }
                val uri = FileProvider.getUriForFile(this@MainActivity, "${BuildConfig.APPLICATION_ID}.fileprovider", apkFile)
                val installIntent = Intent(Intent.ACTION_VIEW).apply {
                    setDataAndType(uri, "application/vnd.android.package-archive")
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
                }
                runCatching { startActivity(installIntent) }
                    .onFailure { Toast.makeText(this@MainActivity, "无法调起安装器：${it.message}", Toast.LENGTH_LONG).show() }
            }
        }
    }

    private fun pruneOtaCache(keepFileName: String? = null) {
        val otaDir = File(cacheDir, "ota")
        if (!otaDir.isDirectory) return
        otaDir.listFiles()?.forEach { f ->
            if (f.isFile && f.name != keepFileName && f.name.endsWith(".apk", ignoreCase = true)) {
                runCatching { f.delete() }
            }
        }
    }

    private fun showTrackedDialog(builder: AlertDialog.Builder, onDismiss: (() -> Unit)? = null) {
        if (isFinishing || isDestroyed) return
        val dialog = builder.create()
        activeDialogs.add(dialog)
        dialog.setOnDismissListener {
            activeDialogs.remove(dialog)
            onDismiss?.invoke()
        }
        dialog.show()
    }

    private fun showEmbeddedOfflineReader() {
        if (!isUnlocked) return
        val owner = store.getActiveServer()
        val nav = navigationId
        lifecycleScope.launch {
            val data = withContext(Dispatchers.IO) {
                OfflinePanel.parse(store.readOfflineSnapshot("feed", owner), store.readOfflineSnapshot("todos_open", owner))
            }
            if (!isUnlocked || isFinishing || isDestroyed || nav != navigationId ||
                owner != store.getActiveServer() || pageReady) return@launch
            readingOffline = true
            pageReady = false
            webView.stopLoading()
            webView.visibility = View.INVISIBLE
            offlinePanel.content(data)
        }
    }

    private fun registerNetworkMonitor() {
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val cb = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                ShareUploadCoordinator.kick(applicationContext)
                OfflineSyncWorker.scheduleIfNeeded(applicationContext)
                runOnUiThread {
                    if (pageReady) evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onNetworkStateChanged(true)")
                }
            }

            override fun onLost(network: Network) {
                runOnUiThread {
                    val caps = cm.getNetworkCapabilities(cm.activeNetwork)
                    val stillOnline = caps?.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) == true
                    if (!stillOnline && pageReady) {
                        evalWebJs("window.EchoBoxWeb && window.EchoBoxWeb.onNetworkStateChanged(false)")
                    }
                }
            }
        }
        networkCallback = cb
        runCatching { cm.registerDefaultNetworkCallback(cb) }
    }

    private fun queryDisplayName(uri: Uri): String? {
        return runCatching {
            contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                if (c.moveToFirst()) c.getString(0) else null
            }
        }.getOrNull()
    }

    private fun evalWebJs(js: String) {
        if (!isFinishing && !isDestroyed) {
            val expected = activeServerUrl
            val owner = activeProfile
            webView.post {
                if (!isDestroyed && canUseNativeBridge() && expected == activeServerUrl && activeProfile == owner &&
                    ServerTrust.isHome(expected, webView.url.orEmpty())) {
                    webView.evaluateJavascript(js, null)
                }
            }
        }
    }

    companion object {
        const val EXTRA_TAB = "extra_tab"
        const val EXTRA_ITEM_ID = "extra_item_id"
        private val CLIPBOARD_URL_REGEX =
            Regex("https?://[^\\s<>\"'\\]）【】《》「」，。！？；、\\u4e00-\\u9fff]+", RegexOption.IGNORE_CASE)
    }
}
