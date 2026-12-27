package com.echobox.app

import android.annotation.SuppressLint
import android.content.Intent
import android.os.Bundle
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.JsResult
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.echobox.app.data.EchoBoxApiClient
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.data.ServerProfile
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.net.URI

class CookieLoginActivity : AppCompatActivity() {

    private data class PlatformSpec(
        val title: String,
        val startUrl: String,
        val cookieDomains: List<String>,
        val allowedNavHostSuffixes: Set<String>,
        val userAgent: String,
        val requiredAnyKeys: Set<String>,
        val hint: String,
        val missingAuthMsg: String,
        val verifyAfterSync: Boolean,
    )

    private lateinit var platform: String
    private lateinit var spec: PlatformSpec
    private lateinit var webView: WebView
    private lateinit var progressBar: ProgressBar
    private lateinit var store: ServerConfigStore
    private lateinit var pinnedServer: ServerProfile
    private lateinit var api: EchoBoxApiClient

    private var heyboxAutoOpenDone = false
    private val activeDialogs = mutableListOf<AlertDialog>()

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_cookie_login)

        store = ServerConfigStore.getInstance(this)
        pinnedServer = store.getActiveServer()
        api = EchoBoxApiClient(store, pinnedServer)
        platform = intent.getStringExtra(EXTRA_PLATFORM)?.lowercase().orEmpty().ifBlank { "bilibili" }
        spec = buildPlatformSpec(platform)

        findViewById<TextView>(R.id.tvCookiePlatformTitle).text = spec.title
        findViewById<TextView>(R.id.tvCookieHint).text = spec.hint
        progressBar = findViewById(R.id.cookieProgressBar)

        findViewById<Button>(R.id.btnCookieClose).setOnClickListener { finish() }
        findViewById<Button>(R.id.btnCookieRefresh).setOnClickListener {
            heyboxAutoOpenDone = false
            webView.reload()
        }

        webView = findViewById(R.id.cookieWebView)
        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        cm.setAcceptThirdPartyCookies(webView, true)

        with(webView.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            useWideViewPort = true
            loadWithOverviewMode = true
            setSupportZoom(true)
            builtInZoomControls = true
            displayZoomControls = false
            javaScriptCanOpenWindowsAutomatically = true
            setSupportMultipleWindows(false)
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            cacheMode = WebSettings.LOAD_DEFAULT
            userAgentString = spec.userAgent
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView?, newProgress: Int) {
                progressBar.progress = newProgress
                progressBar.visibility = if (newProgress in 1..99) View.VISIBLE else View.GONE
            }

            override fun onJsAlert(view: WebView?, url: String?, message: String?, result: JsResult?): Boolean {
                if (isFinishing || isDestroyed) {
                    result?.confirm()
                    return true
                }
                showTrackedDialog(
                    AlertDialog.Builder(this@CookieLoginActivity)
                        .setMessage(message.orEmpty())
                        .setPositiveButton("确定") { _, _ -> result?.confirm() }
                        .setOnCancelListener { result?.cancel() }
                )
                return true
            }

            override fun onJsConfirm(view: WebView?, url: String?, message: String?, result: JsResult?): Boolean {
                if (isFinishing || isDestroyed) {
                    result?.cancel()
                    return true
                }
                showTrackedDialog(
                    AlertDialog.Builder(this@CookieLoginActivity)
                        .setMessage(message.orEmpty())
                        .setPositiveButton("确定") { _, _ -> result?.confirm() }
                        .setNegativeButton("取消") { _, _ -> result?.cancel() }
                        .setOnCancelListener { result?.cancel() }
                )
                return true
            }
        }

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean =
                !isAllowedHost(request.url.toString(), spec.allowedNavHostSuffixes)

            @Deprecated("For older WebView implementations")
            override fun shouldOverrideUrlLoading(view: WebView, url: String): Boolean =
                !isAllowedHost(url, spec.allowedNavHostSuffixes)

            override fun onPageFinished(view: WebView, url: String) {
                super.onPageFinished(view, url)
                lifecycleScope.launch(Dispatchers.IO) { CookieManager.getInstance().flush() }
                if (platform == "heybox" && isAllowedHost(url, setOf("xiaoheihe.cn"))) {
                    injectHeyboxMobileLoginFix(view, autoOpen = !heyboxAutoOpenDone)
                    heyboxAutoOpenDone = true
                }
            }
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) {
                    webView.goBack()
                } else {
                    finish()
                }
            }
        })

        webView.loadUrl(spec.startUrl)

        val btnSync = findViewById<Button>(R.id.btnSyncCookieNow)
        btnSync.setOnClickListener {
            collectAndSyncCookies(cm, btnSync)
        }
    }

    override fun onDestroy() {
        activeDialogs.toList().forEach { runCatching { it.dismiss() } }
        activeDialogs.clear()
        if (::webView.isInitialized) {
            runCatching {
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

    private fun showTrackedDialog(builder: AlertDialog.Builder) {
        if (isFinishing || isDestroyed) return
        val dialog = builder.create()
        activeDialogs.add(dialog)
        dialog.setOnDismissListener { activeDialogs.remove(dialog) }
        dialog.show()
    }

    private fun buildPlatformSpec(p: String): PlatformSpec {
        return when (p) {
            "heybox" -> PlatformSpec(
                title = "🎮 登录小黑盒同步 Cookie",
                startUrl = "https://www.xiaoheihe.cn/app/bbs/home",
                allowedNavHostSuffixes = setOf("xiaoheihe.cn", "max-c.com", "qq.com", "gtimg.com", "geetest.com"),
                cookieDomains = listOf(
                    "https://www.xiaoheihe.cn/",
                    "https://api.xiaoheihe.cn/",
                    "https://xiaoheihe.cn/",
                ),
                // Match heybox_parser.py PC web UA (avoids Android `; wv)` WebView flag & weboutapp redirects)
                userAgent = DESKTOP_CHROME_UA,
                requiredAnyKeys = setOf("user_pkey", "pkey"),
                hint = "已为手机屏自动适配小黑盒登录窗：勾选用户协议并完成手机号/密码登录后，点下方按钮同步并验活",
                missingAuthMsg = "尚未检测到小黑盒登录凭证（缺少 user_pkey），请先勾选用户协议并完成账号登录",
                verifyAfterSync = true,
            )
            "douyin" -> PlatformSpec(
                title = "🎵 登录抖音同步 Cookie",
                startUrl = "https://www.douyin.com/",
                allowedNavHostSuffixes = setOf(
                    "douyin.com", "iesdouyin.com", "bytedance.com", "snssdk.com",
                    "zijieapi.com", "byteimg.com", "byted-static.com", "geetest.com",
                ),
                cookieDomains = listOf(
                    "https://www.douyin.com/",
                    "https://douyin.com/",
                    "https://www.iesdouyin.com/",
                    "https://sso.douyin.com/",
                    "https://creator.douyin.com/",
                ),
                userAgent = MOBILE_CHROME_UA,
                requiredAnyKeys = setOf("sessionid", "sessionid_ss", "sid_tt", "ttwid", "passport_csrf_token"),
                hint = "完成抖音账号登录后点击下方按钮同步，将自动检测抖音登录态是否有效",
                missingAuthMsg = "尚未检测到抖音 Cookie，请等待页面加载或完成登录后重试",
                verifyAfterSync = true,
            )
            "xiaohongshu" -> PlatformSpec(
                title = "📕 登录小红书同步 Cookie",
                startUrl = "https://www.xiaohongshu.com/",
                allowedNavHostSuffixes = setOf("xiaohongshu.com", "xhscdn.com", "geetest.com"),
                cookieDomains = listOf(
                    "https://www.xiaohongshu.com/",
                    "https://edith.xiaohongshu.com/",
                    "https://xiaohongshu.com/",
                ),
                userAgent = MOBILE_CHROME_UA,
                requiredAnyKeys = setOf("web_session", "a1"),
                hint = "完成小红书登录后点击下方按钮同步，将自动检测小红书登录态是否有效",
                missingAuthMsg = "尚未检测到小红书登录 Cookie（web_session / a1），请先完成账号登录",
                verifyAfterSync = true,
            )
            "zhihu" -> PlatformSpec(
                title = "📘 登录知乎同步 Cookie",
                startUrl = "https://www.zhihu.com/signin",
                allowedNavHostSuffixes = setOf("zhihu.com", "zhimg.com", "geetest.com"),
                cookieDomains = listOf(
                    "https://www.zhihu.com/",
                    "https://zhuanlan.zhihu.com/",
                    "https://zhihu.com/",
                ),
                userAgent = MOBILE_CHROME_UA,
                requiredAnyKeys = setOf("z_c0"),
                hint = "完成知乎登录后点击下方按钮一键同步到云端",
                missingAuthMsg = "尚未检测到知乎登录 Cookie（z_c0），请先完成账号登录",
                verifyAfterSync = false,
            )
            else -> PlatformSpec(
                title = "📺 登录 B站同步 Cookie",
                startUrl = "https://passport.bilibili.com/h5-app/passport/login",
                allowedNavHostSuffixes = setOf("bilibili.com", "biligame.com", "geetest.com"),
                cookieDomains = listOf(
                    "https://www.bilibili.com/",
                    "https://api.bilibili.com/",
                    "https://bilibili.com/",
                ),
                userAgent = MOBILE_CHROME_UA,
                requiredAnyKeys = setOf("SESSDATA"),
                hint = "完成 B站登录后点击下方按钮同步，将自动调用 B站接口验活",
                missingAuthMsg = "尚未检测到 B站登录凭证（SESSDATA），请先完成账号登录",
                verifyAfterSync = true,
            )
        }
    }

    /**
     * HeyBox's web login dialog (`.website-login__panel`) is hardcoded to 570px wide inside
     * `.website-login-mask { overflow: hidden }`, which clips the agreement checkbox (`x=-58px`)
     * and form edges off-screen on phones, making login impossible. Injecting responsive CSS
     * stacks the panel cleanly within 360px and auto-opens `.login-btn` when logged out.
     */
    private fun injectHeyboxMobileLoginFix(view: WebView, autoOpen: Boolean) {
        val js = """
            (function() {
              try {
                if (!document.querySelector('meta[name="viewport"]')) {
                  var m = document.createElement('meta');
                  m.name = 'viewport';
                  m.content = 'width=device-width, initial-scale=1.0, maximum-scale=3.0';
                  document.head.appendChild(m);
                }
                if (!document.getElementById('echobox-heybox-mobile-fix')) {
                  var st = document.createElement('style');
                  st.id = 'echobox-heybox-mobile-fix';
                  st.textContent = [
                    '.website-login-mask{overflow-y:auto!important;overflow-x:hidden!important;padding:16px 10px!important;box-sizing:border-box!important;align-items:flex-start!important;}',
                    '.website-login{width:100%!important;max-width:360px!important;margin:auto!important;}',
                    '.website-login .website-login__panel{width:100%!important;height:auto!important;flex-direction:column!important;border-radius:16px!important;}',
                    '.website-login .website-login__left{width:100%!important;height:auto!important;padding:22px 18px 18px!important;box-sizing:border-box!important;}',
                    '.website-login .website-login__right{width:100%!important;height:auto!important;padding:12px 18px 20px!important;box-sizing:border-box!important;border-top:1px solid rgba(20,25,30,.08)!important;}',
                    '.website-login .website-login__close{top:8px!important;right:8px!important;}',
                    '.website-login .website-login__agreement{padding:6px 0!important;}',
                    '.website-login .website-login__agreement-choose{padding:4px 6px 4px 0!important;}',
                    'iframe[src*="captcha"],iframe[src*="turing.captcha"]{max-width:100vw!important;}'
                  ].join('');
                  document.head.appendChild(st);
                }
                var autoOpen = ${if (autoOpen) "true" else "false"};
                if (autoOpen && !document.querySelector('.website-login')) {
                  var tries = 0;
                  var timer = setInterval(function() {
                    tries++;
                    if (document.querySelector('.website-login')) {
                      clearInterval(timer);
                      return;
                    }
                    var btn = document.querySelector('.login-btn');
                    if (btn && btn.getClientRects().length && getComputedStyle(btn).visibility === 'visible') {
                      btn.click();
                      clearInterval(timer);
                    } else if (tries >= 20) {
                      clearInterval(timer);
                    }
                  }, 300);
                }
              } catch (e) {}
            })();
        """.trimIndent()
        view.evaluateJavascript(js, null)
    }

    private fun collectAndSyncCookies(cm: CookieManager, btnSync: Button) {
        btnSync.isEnabled = false
        lifecycleScope.launch {
            withContext(Dispatchers.IO) { cm.flush() }
            if (isFinishing || isDestroyed) return@launch
            collectAndSyncCookiesAfterFlush(cm, btnSync)
        }
    }

    private fun collectAndSyncCookiesAfterFlush(cm: CookieManager, btnSync: Button) {
        fun cancelSync() {
            btnSync.isEnabled = true
            Toast.makeText(this, "服务器配置已切换，已取消同步 Cookie", Toast.LENGTH_LONG).show()
        }
        if (store.getActiveServer().id != pinnedServer.id) return cancelSync()

        val mergedMap = linkedMapOf<String, String>()
        for (domain in spec.cookieDomains) {
            val raw = cm.getCookie(domain).orEmpty()
            for (pair in raw.split(";")) {
                val idx = pair.indexOf('=')
                if (idx > 0) {
                    val k = pair.substring(0, idx).trim()
                    val v = pair.substring(idx + 1).trim()
                    if (k.isNotEmpty() && v.isNotEmpty() && !v.equals("null", ignoreCase = true) && !v.equals("undefined", ignoreCase = true)) {
                        mergedMap[k] = v
                    }
                }
            }
        }

        if (mergedMap.isEmpty()) {
            btnSync.isEnabled = true
            Toast.makeText(this, "尚未检测到登录 Cookie，请先完成账号登录", Toast.LENGTH_SHORT).show()
            return
        }

        val requiredLower = spec.requiredAnyKeys.mapTo(hashSetOf<String>()) { it.lowercase() }
        if (requiredLower.isNotEmpty() && mergedMap.keys.none { it.lowercase() in requiredLower }) {
            btnSync.isEnabled = true
            Toast.makeText(this, spec.missingAuthMsg, Toast.LENGTH_LONG).show()
            return
        }

        val cookieHeader = mergedMap.entries.joinToString("; ") { "${it.key}=${it.value}" }
        lifecycleScope.launch(Dispatchers.IO) {
            if (store.getActiveServer().id != pinnedServer.id) {
                withContext(Dispatchers.Main) { cancelSync() }
                return@launch
            }
            val (savedOk, saveMsg) = api.updatePlatformCookie(platform, cookieHeader)
            val (doneOk, prefix, displayMsg) = when {
                !savedOk -> Triple(false, "❌ ", saveMsg)
                spec.verifyAfterSync -> {
                    val (testOk, testMsg) = api.testPlatformCookie(platform)
                    Triple(testOk, if (testOk) "✅ " else "⚠️ ", testMsg)
                }
                else -> Triple(true, "✅ ", saveMsg)
            }
            withContext(Dispatchers.Main) {
                btnSync.isEnabled = true
                Toast.makeText(this@CookieLoginActivity, prefix + displayMsg, Toast.LENGTH_LONG).show()
                if (doneOk) {
                    setResult(RESULT_OK, Intent().putExtra(EXTRA_PLATFORM, platform))
                    finish()
                }
            }
        }
    }

    internal companion object {
        fun isAllowedHost(url: String?, suffixes: Set<String>): Boolean {
            val uri = runCatching { URI(url ?: return false) }.getOrNull() ?: return false
            if (!"https".equals(uri.scheme, ignoreCase = true) || uri.rawUserInfo != null) return false
            val host = uri.host?.lowercase() ?: return false
            return suffixes.any { host == it || host.endsWith(".$it") }
        }

        const val EXTRA_PLATFORM = "extra_platform"
        private const val DESKTOP_CHROME_UA =
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        private const val MOBILE_CHROME_UA =
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    }
}
