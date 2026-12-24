package com.echobox.app

import android.content.Intent
import android.os.Bundle
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.echobox.app.data.EchoBoxApiClient
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.data.ServerTrust
import com.echobox.app.data.ShareUploadCoordinator
import com.echobox.app.widget.EchoBoxWidgetProvider
import com.echobox.app.worker.OfflineSyncWorker
import com.google.android.material.switchmaterial.SwitchMaterial
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class NativeSettingsActivity : AppCompatActivity() {

    private lateinit var store: ServerConfigStore
    private lateinit var api: EchoBoxApiClient
    private lateinit var serverListContainer: LinearLayout
    private lateinit var etName: EditText
    private lateinit var etUrl: EditText
    private lateinit var etToken: EditText
    private lateinit var tvQueueStatus: TextView

    private val requestPictures = registerForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.RequestPermission()
    ) { granted ->
        store.screenshotHintsEnabled = granted
        findViewById<SwitchMaterial>(R.id.swScreenshotHints).isChecked = granted
        if (!granted) Toast.makeText(this, "仍可用附件选择单张图片", Toast.LENGTH_SHORT).show()
        setResult(RESULT_OK)
    }

    private val requestNotifications = registerForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.RequestPermission()
    ) { granted ->
        Toast.makeText(this, if (granted) "已开启提醒通知" else "可在系统通知设置中管理提醒", Toast.LENGTH_SHORT).show()
        if (!granted) notificationSettings()
    }

    private fun notificationSettings() {
        runCatching {
            startActivity(Intent(android.provider.Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                .putExtra(android.provider.Settings.EXTRA_APP_PACKAGE, packageName))
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(android.view.WindowManager.LayoutParams.FLAG_SECURE)
        setContentView(R.layout.activity_native_settings)

        store = ServerConfigStore.getInstance(this)
        if (!store.storageAvailable) {
            Toast.makeText(this, "暂时无法访问安全存储，请解锁设备后再试", Toast.LENGTH_LONG).show()
            finish()
            return
        }
        api = EchoBoxApiClient(store)

        serverListContainer = findViewById(R.id.serverListContainer)
        etName = findViewById(R.id.etServerName)
        etUrl = findViewById(R.id.etServerUrl)
        etToken = findViewById(R.id.etServerToken)
        etToken.isSaveEnabled = false
        etToken.importantForAutofill = android.view.View.IMPORTANT_FOR_AUTOFILL_NO
        tvQueueStatus = findViewById(R.id.tvOfflineQueueStatus)

        findViewById<Button>(R.id.btnSettingsBack).setOnClickListener { finish() }

        val active = store.getActiveServer()
        if (ServerTrust.isPlaceholder(active.baseUrl)) {
            etName.setText("")
            etUrl.setText("")
        } else {
            etName.setText(active.name)
            etUrl.setText(active.baseUrl)
        }
        etToken.hint = if (active.accessToken.isNotBlank()) "已加密保存（留空保持不变）" else "填入 ACCESS_TOKEN"

        findViewById<Button>(R.id.btnSaveServer).setOnClickListener {
            val url = etUrl.text.toString().trim()
            if (url.isBlank()) {
                Toast.makeText(this, "请填写服务器地址", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            val normalized = ServerConfigStore.normalizeBaseUrl(url)
            if (ServerTrust.isPlaceholder(normalized)) {
                Toast.makeText(this, "请将示例地址替换为你自己的 HTTPS 服务器地址", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            if (!ServerTrust.valid(normalized) || !store.storageAvailable) {
                Toast.makeText(this, "请检查 HTTPS 地址及系统安全存储状态", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            val profile = store.upsertAndActivateServer(etName.text.toString(), normalized, etToken.text.toString())
            if (profile.accessToken.isNotBlank()) {
                lifecycleScope.launch(Dispatchers.IO) {
                    store.resumeAuthorized(profile)
                    ShareUploadCoordinator.kick(applicationContext)
                }
            }
            etUrl.setText(normalized)
            etToken.setText("")
            EchoBoxWidgetProvider.requestRefresh(applicationContext)
            Toast.makeText(this, "✅ 已加密保存并切换服务器", Toast.LENGTH_SHORT).show()
            setResult(RESULT_OK)
            renderServers()
        }

        findViewById<Button>(R.id.btnTestServer).setOnClickListener {
            val url = etUrl.text.toString().trim().ifBlank { store.getActiveServer().baseUrl }
            val target = ServerConfigStore.normalizeBaseUrl(url)
            if (ServerTrust.isPlaceholder(target)) {
                Toast.makeText(this, "请先填写你自己的 HTTPS 服务器地址", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            val tok = etToken.text.toString().trim().ifBlank {
                store.getServers().firstOrNull { it.baseUrl == target }?.accessToken.orEmpty()
            }
            Toast.makeText(this, "正在测试连通性...", Toast.LENGTH_SHORT).show()
            lifecycleScope.launch(Dispatchers.IO) {
                val (ok, msg) = api.testServer(url, tok)
                withContext(Dispatchers.Main) {
                    Toast.makeText(this@NativeSettingsActivity, (if (ok) "✅ " else "❌ ") + msg, Toast.LENGTH_LONG).show()
                }
            }
        }

        val etPairCode = findViewById<EditText>(R.id.etPairCode)
        etPairCode.isSaveEnabled = false
        etPairCode.importantForAutofill = android.view.View.IMPORTANT_FOR_AUTOFILL_NO
        val btnClaimPair = findViewById<Button>(R.id.btnClaimPairCode)
        etPairCode.setOnEditorActionListener { _, action, _ ->
            if (action == android.view.inputmethod.EditorInfo.IME_ACTION_DONE) {
                if (btnClaimPair.isEnabled) btnClaimPair.performClick()
                true
            } else false
        }
        btnClaimPair.setOnClickListener {
            val url = etUrl.text.toString().trim()
            val code = etPairCode.text.toString().trim().replace("-", "").uppercase()
            if (url.isBlank()) {
                Toast.makeText(this, "请先在上方填写你的 HTTPS 服务器地址", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            val normalized = ServerConfigStore.normalizeBaseUrl(url)
            if (ServerTrust.isPlaceholder(normalized) || !ServerTrust.valid(normalized)) {
                Toast.makeText(this, "请填写你自己的受信任 HTTPS 服务器地址", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            if (!store.storageAvailable) {
                Toast.makeText(this, "无法加密保存密钥，请检查系统安全存储", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            if (!code.matches(Regex("[A-Z0-9]{8}"))) {
                Toast.makeText(this, "请输入 8 位配对码", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            btnClaimPair.isEnabled = false
            Toast.makeText(this, "正在配对…", Toast.LENGTH_SHORT).show()
            lifecycleScope.launch(Dispatchers.IO) {
                val (ok, result) = api.claimPairCode(normalized, code)
                withContext(Dispatchers.Main) {
                    btnClaimPair.isEnabled = true
                    if (ok && store.storageAvailable) {
                        val profile = store.upsertAndActivateServer(etName.text.toString(), normalized, result)
                        if (profile.accessToken.isNotBlank()) {
                            lifecycleScope.launch(Dispatchers.IO) {
                                store.resumeAuthorized(profile)
                                ShareUploadCoordinator.kick(applicationContext)
                            }
                        }
                        etUrl.setText(normalized)
                        etToken.setText("")
                        etPairCode.setText("")
                        EchoBoxWidgetProvider.requestRefresh(applicationContext)
                        Toast.makeText(this@NativeSettingsActivity, "✅ 配对成功，密钥已加密保存！", Toast.LENGTH_SHORT).show()
                        setResult(RESULT_OK)
                        finish()
                    } else {
                        val message = if (ok) "无法加密保存密钥，请检查系统安全存储" else result
                        Toast.makeText(this@NativeSettingsActivity, message, Toast.LENGTH_LONG).show()
                    }
                }
            }
        }

        findViewById<SwitchMaterial>(R.id.swClipboardHints).apply {
            isChecked = store.clipboardHintsEnabled
            setOnCheckedChangeListener { _, checked ->
                store.clipboardHintsEnabled = checked
                setResult(RESULT_OK)
            }
        }
        val mediaAccess = if (android.os.Build.VERSION.SDK_INT >= 33)
            android.Manifest.permission.READ_MEDIA_IMAGES else android.Manifest.permission.READ_EXTERNAL_STORAGE
        findViewById<SwitchMaterial>(R.id.swScreenshotHints).apply {
            isChecked = store.screenshotHintsEnabled && checkSelfPermission(mediaAccess) == android.content.pm.PackageManager.PERMISSION_GRANTED
            setOnCheckedChangeListener { _, checked ->
                if (checked && checkSelfPermission(mediaAccess) != android.content.pm.PackageManager.PERMISSION_GRANTED) {
                    requestPictures.launch(mediaAccess)
                } else {
                    store.screenshotHintsEnabled = checked
                    setResult(RESULT_OK)
                }
            }
        }
        findViewById<Button>(R.id.btnNotificationAccess).setOnClickListener {
            if (android.os.Build.VERSION.SDK_INT >= 33 && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) !=
                android.content.pm.PackageManager.PERMISSION_GRANTED) {
                requestNotifications.launch(android.Manifest.permission.POST_NOTIFICATIONS)
            } else notificationSettings()
        }
        val swBio = findViewById<SwitchMaterial>(R.id.swBiometric)
        swBio.isChecked = store.biometricLockEnabled
        swBio.setOnCheckedChangeListener { _, isChecked ->
            if (isChecked) {
                val manager = androidx.biometric.BiometricManager.from(this)
                val modes = androidx.biometric.BiometricManager.Authenticators.BIOMETRIC_WEAK or
                    androidx.biometric.BiometricManager.Authenticators.DEVICE_CREDENTIAL
                if (manager.canAuthenticate(modes) != androidx.biometric.BiometricManager.BIOMETRIC_SUCCESS) {
                    swBio.isChecked = false
                    Toast.makeText(this, "请先在系统设置中添加解锁方式", Toast.LENGTH_LONG).show()
                    return@setOnCheckedChangeListener
                }
                androidx.core.app.NotificationManagerCompat.from(this).cancelAll()
            }
            store.biometricLockEnabled = isChecked
            EchoBoxWidgetProvider.requestRefresh(applicationContext)
            setResult(RESULT_OK)
            Toast.makeText(this, if (isChecked) "🔐 已开启生物识别应用锁" else "已关闭应用锁", Toast.LENGTH_SHORT).show()
        }

        findViewById<Button>(R.id.btnCookieBili).setOnClickListener { openCookieLogin("bilibili") }
        findViewById<Button>(R.id.btnCookieHeybox).setOnClickListener { openCookieLogin("heybox") }
        findViewById<Button>(R.id.btnCookieDouyin).setOnClickListener { openCookieLogin("douyin") }
        findViewById<Button>(R.id.btnCookieXhs).setOnClickListener { openCookieLogin("xiaohongshu") }
        findViewById<Button>(R.id.btnCookieZhihu).setOnClickListener { openCookieLogin("zhihu") }

        findViewById<Button>(R.id.btnSyncOfflineNow).setOnClickListener {
            ShareUploadCoordinator.kick(applicationContext)
            OfflineSyncWorker.scheduleNow(applicationContext, replace = true)
            Toast.makeText(this, "📡 已触发后台离线续传任务", Toast.LENGTH_SHORT).show()
        }

        findViewById<Button>(R.id.btnCheckOtaNow).setOnClickListener {
            lifecycleScope.launch(Dispatchers.IO) {
                val info = api.checkOtaVersion(BuildConfig.VERSION_CODE)
                withContext(Dispatchers.Main) {
                    val msg = when {
                        info == null -> "检查更新失败，请检查服务器连通性"
                        info.hasRelease && info.hasUpdate -> "发现新版 v${info.versionName}，返回主页将弹出下载安装"
                        else -> "当前已是最新版本 (v${BuildConfig.VERSION_NAME})"
                    }
                    Toast.makeText(this@NativeSettingsActivity, msg, Toast.LENGTH_LONG).show()
                    if (info?.hasUpdate == true) {
                        setResult(RESULT_OK, Intent().putExtra("check_ota", true))
                        finish()
                    }
                }
            }
        }

        findViewById<TextView>(R.id.tvAppVersionInfo).text =
            "EchoBox Android v${BuildConfig.VERSION_NAME} (code ${BuildConfig.VERSION_CODE}) · MIT License"

        renderServers()
        refreshQueueCount()
    }

    override fun onResume() {
        super.onResume()
        if (::store.isInitialized && store.storageAvailable) {
            refreshQueueCount()
        }
    }

    private fun renderServers() {
        serverListContainer.removeAllViews()
        val servers = store.getServers()
        val activeId = store.getActiveServer().id
        for (srv in servers) {
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                setPadding(0, 6, 0, 6)
            }
            val btnUse = Button(this).apply {
                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                val prefix = if (srv.id == activeId) "✓ " else ""
                text = "$prefix${srv.name} (${srv.baseUrl})"
                isAllCaps = false
                setOnClickListener {
                    store.setActiveServerId(srv.id)
                    androidx.core.app.NotificationManagerCompat.from(this@NativeSettingsActivity).cancelAll()
                    EchoBoxWidgetProvider.requestRefresh(applicationContext)
                    etName.setText(srv.name)
                    etUrl.setText(srv.baseUrl)
                    etToken.setText("")
                    etToken.hint = if (srv.accessToken.isNotBlank()) "已加密保存（留空保持不变）" else "填入 ACCESS_TOKEN"
                    setResult(RESULT_OK)
                    renderServers()
                    Toast.makeText(this@NativeSettingsActivity, "已切换到 ${srv.name}", Toast.LENGTH_SHORT).show()
                }
            }
            row.addView(btnUse)
            if (servers.size > 1) {
                val btnDel = Button(this).apply {
                    text = "删"
                    setOnClickListener {
                        if (store.getOfflineQueue().any { it.serverId == srv.id }) {
                            Toast.makeText(this@NativeSettingsActivity, "请先同步此服务器的离线内容，再移除配置", Toast.LENGTH_LONG).show()
                            return@setOnClickListener
                        }
                        store.deleteServer(srv.id)
                        EchoBoxWidgetProvider.requestRefresh(applicationContext)
                        setResult(RESULT_OK)
                        renderServers()
                    }
                }
                row.addView(btnDel)
            }
            serverListContainer.addView(row)
        }
    }

    private fun refreshQueueCount() {
        val cnt = store.getOfflineQueue().size
        tvQueueStatus.text = "📡 离线待续传队列：$cnt 条"
    }

    private fun openCookieLogin(platform: String) {
        val intent = Intent(this, CookieLoginActivity::class.java).apply {
            putExtra(CookieLoginActivity.EXTRA_PLATFORM, platform)
        }
        startActivity(intent)
    }
}
