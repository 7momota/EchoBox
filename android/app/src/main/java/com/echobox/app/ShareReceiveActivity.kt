package com.echobox.app

import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.OpenableColumns
import android.view.View
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.echobox.app.data.CollectionItem
import com.echobox.app.data.EchoBoxApiClient
import com.echobox.app.data.OfflineQueueEntry
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.util.ExtractedShareLink
import com.echobox.app.util.WeChatZipHelper
import com.echobox.app.worker.OfflineSyncWorker
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.io.FileOutputStream
import java.util.UUID

class ShareReceiveActivity : AppCompatActivity() {

    private var selectedServer = ""
    private var selectedProfile: com.echobox.app.data.ServerProfile? = null
    private var ready = false
    private lateinit var store: ServerConfigStore
    private lateinit var api: EchoBoxApiClient

    private var sharedText: String = ""
    private var sharedUris: List<Uri> = emptyList()
    private var extractedWeChatLinks: List<ExtractedShareLink> = emptyList()
    private var extractedWeChatProse: String = ""
    private var collections: List<CollectionItem> = emptyList()

    private lateinit var tvPreview: TextView
    private lateinit var tvStatus: TextView
    private lateinit var etNote: EditText
    private lateinit var spCollection: Spinner
    private lateinit var btnSubmit: Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_share_receive)

        store = ServerConfigStore(this)
        if (!store.storageAvailable) {
            android.widget.Toast.makeText(this, "安全存储暂不可用，请稍后重试", android.widget.Toast.LENGTH_LONG).show()
            finish()
            return
        }
        if (store.biometricLockEnabled) {
            window.addFlags(android.view.WindowManager.LayoutParams.FLAG_SECURE)
            findViewById<View>(android.R.id.content).visibility = View.INVISIBLE
            val auth = androidx.biometric.BiometricManager.Authenticators.BIOMETRIC_WEAK or
                androidx.biometric.BiometricManager.Authenticators.DEVICE_CREDENTIAL
            val prompt = androidx.biometric.BiometricPrompt(
                this, androidx.core.content.ContextCompat.getMainExecutor(this),
                object : androidx.biometric.BiometricPrompt.AuthenticationCallback() {
                    override fun onAuthenticationSucceeded(result: androidx.biometric.BiometricPrompt.AuthenticationResult) {
                        if (!isFinishing && !isDestroyed) prepareShare()
                    }
                    override fun onAuthenticationError(errorCode: Int, errString: CharSequence) {
                        finish()
                    }
                },
            )
            prompt.authenticate(androidx.biometric.BiometricPrompt.PromptInfo.Builder()
                .setTitle("解锁后分享至 EchoBox").setAllowedAuthenticators(auth).build())
        } else {
            prepareShare()
        }
    }

    private fun prepareShare() {
        if (ready) return
        ready = true
        findViewById<View>(android.R.id.content).visibility = View.VISIBLE
        val srv = store.getActiveServer()
        selectedProfile = srv
        selectedServer = srv.id
        api = EchoBoxApiClient(store, srv)
        findViewById<TextView>(R.id.tvShareServer).text = srv.name
        tvPreview = findViewById(R.id.tvSharePreview)
        tvStatus = findViewById(R.id.tvShareStatus)
        etNote = findViewById(R.id.etShareNote)
        spCollection = findViewById(R.id.spShareCollection)
        btnSubmit = findViewById(R.id.btnShareSubmit)

        findViewById<View>(R.id.shareBackdrop).setOnClickListener { finish() }
        findViewById<Button>(R.id.btnShareCancel).setOnClickListener { finish() }
        btnSubmit.setOnClickListener { submitSharedPayload() }

        parseIncomingIntent(intent)
        populateCollectionsAsync()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (ready) parseIncomingIntent(intent)
    }

    private fun parseIncomingIntent(i: Intent?) {
        if (i == null || i.action !in setOf(Intent.ACTION_SEND, Intent.ACTION_SEND_MULTIPLE)) {
            finish()
            return
        }
        extractedWeChatLinks = emptyList()
        extractedWeChatProse = ""
        val row = findViewById<LinearLayout>(R.id.shareImagesRow)
        row.removeAllViews()
        findViewById<View>(R.id.shareImagesScroll).visibility = View.GONE

        val subject = i.getStringExtra(Intent.EXTRA_SUBJECT).orEmpty().trim()
        val extraText = i.getStringExtra(Intent.EXTRA_TEXT).orEmpty().trim()
        sharedText = listOf(subject, extraText)
            .filter { it.isNotBlank() }
            .distinct()
            .joinToString("\n")
            .trim()

        val uris = mutableListOf<Uri>()
        when (i.action) {
            Intent.ACTION_SEND -> {
                val u = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    i.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)
                } else {
                    @Suppress("DEPRECATION")
                    i.getParcelableExtra(Intent.EXTRA_STREAM)
                }
                if (u != null) uris.add(u)
            }
            Intent.ACTION_SEND_MULTIPLE -> {
                val list = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    i.getParcelableArrayListExtra(Intent.EXTRA_STREAM, Uri::class.java)
                } else {
                    @Suppress("DEPRECATION")
                    i.getParcelableArrayListExtra(Intent.EXTRA_STREAM)
                }
                if (list != null) uris.addAll(list.take(9))
            }
        }
        // Do not open file:// paths, our FileProvider or inaccessible URIs supplied by other apps.
        sharedUris = uris.filter { uri ->
            uri.scheme == "content" && !uri.authority.isNullOrBlank() &&
                uri.authority != "$packageName.fileprovider" &&
                (checkUriPermission(uri, android.os.Process.myPid(), android.os.Process.myUid(),
                    Intent.FLAG_GRANT_READ_URI_PERMISSION) == android.content.pm.PackageManager.PERMISSION_GRANTED ||
                    runCatching { contentResolver.getType(uri) != null }.getOrDefault(false))
        }

        if (sharedText.isBlank() && sharedUris.isEmpty()) {
            Toast.makeText(this, "未检测到可收藏的链接、文字或文件", Toast.LENGTH_SHORT).show()
            finish()
            return
        }

        if (sharedUris.isNotEmpty()) {
            val fileSummary = sharedUris.joinToString("、") { queryDisplayName(it) ?: "附件" }
            tvPreview.text = if (sharedText.isNotBlank()) {
                "📎 共 ${sharedUris.size} 个文件（$fileSummary）\n$sharedText"
            } else {
                "📎 共 ${sharedUris.size} 个文件：$fileSummary"
            }
            var shownImgs = 0
            for (u in sharedUris.take(6)) {
                val mime = runCatching { contentResolver.getType(u) }.getOrNull().orEmpty()
                if (mime.startsWith("image/")) {
                    val iv = ImageView(this).apply {
                        val sizePx = (72 * resources.displayMetrics.density).toInt()
                        layoutParams = LinearLayout.LayoutParams(sizePx, sizePx).apply { marginEnd = 14 }
                        scaleType = ImageView.ScaleType.CENTER_CROP
                        setImageURI(u)
                    }
                    row.addView(iv)
                    shownImgs++
                }
            }
            if (shownImgs > 0) findViewById<View>(R.id.shareImagesScroll).visibility = View.VISIBLE

            // Auto-inspect WeChat exported chat ZIP (`聊天记录_*.zip`) so user sees real links/content directly
            if (sharedUris.size == 1) {
                val singleUri = sharedUris[0]
                val fname = queryDisplayName(singleUri).orEmpty()
                val mime = runCatching { contentResolver.getType(singleUri) }.getOrNull().orEmpty()
                if (WeChatZipHelper.looksLikeZipCandidate(fname, mime)) {
                    inspectWeChatZipAsync(singleUri, fname)
                }
            }
        } else {
            tvPreview.text = sharedText
        }
    }

    private fun inspectWeChatZipAsync(uri: Uri, filename: String) {
        btnSubmit.isEnabled = false
        tvPreview.text = "📦 正在解包微信分享内容..."
        lifecycleScope.launch(Dispatchers.IO) {
            val preview = WeChatZipHelper.inspectWeChatZip(contentResolver, uri, filename)
            withContext(Dispatchers.Main) {
                btnSubmit.isEnabled = true
                if (!preview.isChatExport) {
                    tvPreview.text = if (sharedText.isNotBlank()) {
                        "📎 1 个压缩文件（$filename）\n$sharedText"
                    } else {
                        "📎 1 个压缩文件：$filename"
                    }
                    return@withContext
                }
                when (preview.mode) {
                    "urls" -> {
                        extractedWeChatLinks = preview.links
                        extractedWeChatProse = preview.extraProse
                        sharedUris = emptyList()
                        tvPreview.text = if (preview.links.size == 1) {
                            val item = preview.links[0]
                            val titleLine = if (item.title.isNotBlank()) "${item.title}\n" else ""
                            "🔗 已从微信分享自动提取链接：\n$titleLine${item.url}"
                        } else {
                            val listTxt = preview.links.mapIndexed { idx, it ->
                                "${idx + 1}. ${it.title.ifBlank { it.url }}"
                            }.joinToString("\n")
                            "🔗 已从微信分享提取 ${preview.links.size} 条链接：\n$listTxt"
                        }
                    }
                    "chat_text" -> {
                        sharedText = listOf(sharedText, preview.chatText)
                            .filter { it.isNotBlank() }
                            .distinct()
                            .joinToString("\n")
                        sharedUris = emptyList()
                        tvPreview.text = "💬 已提取微信聊天记录：\n${preview.chatText.take(260)}"
                    }
                    "server_unpack" -> {
                        tvPreview.text = "💬 微信聊天记录包（含文字与 ${preview.attachmentCount} 个附件，提交后云端将自动解包入库）"
                    }
                    else -> {
                        tvPreview.text = "📎 1 个压缩文件：$filename"
                    }
                }
            }
        }
    }

    private fun populateCollectionsAsync() {
        val defaultList = listOf("（不指定专题）")
        spCollection.adapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, defaultList)
        lifecycleScope.launch(Dispatchers.IO) {
            val cols = api.fetchCollections()
            collections = cols
            val names = listOf("（不指定专题）") + cols.map { "🏷️ ${it.name}" }
            withContext(Dispatchers.Main) {
                spCollection.adapter = ArrayAdapter(
                    this@ShareReceiveActivity,
                    android.R.layout.simple_spinner_dropdown_item,
                    names,
                )
            }
        }
    }

    private fun submitSharedPayload() {
        if (selectedProfile != store.getActiveServer()) {
            Toast.makeText(this, "服务器配置已变化，请重新分享", Toast.LENGTH_LONG).show()
            finish()
            return
        }
        if (store.getActiveServer().accessToken.isBlank()) {
            Toast.makeText(this, "请先打开 EchoBox 配置服务器与 ACCESS_TOKEN", Toast.LENGTH_LONG).show()
            startActivity(Intent(this, NativeSettingsActivity::class.java))
            finish()
            return
        }

        val note = etNote.text?.toString()?.trim().orEmpty()
        val colIdx = spCollection.selectedItemPosition - 1
        val colId = if (colIdx in collections.indices) collections[colIdx].id else ""

        btnSubmit.isEnabled = false
        tvStatus.visibility = View.VISIBLE
        tvStatus.text = "⏳ 正在静默上传到 EchoBox..."

        lifecycleScope.launch(Dispatchers.IO) {
            if (extractedWeChatLinks.isNotEmpty()) {
                var okCount = 0
                var dupCount = 0
                var appendedCount = 0
                var queuedCount = 0
                var lastDupTitle = ""
                for ((idx, item) in extractedWeChatLinks.withIndex()) {
                    val parts = mutableListOf<String>()
                    if (item.title.isNotBlank() && !item.url.contains(item.title)) {
                        parts.add(item.title)
                    }
                    parts.add(item.url)
                    if (idx == 0 && extractedWeChatLinks.size == 1 && extractedWeChatProse.isNotBlank()) {
                        parts.add(extractedWeChatProse)
                    }
                    val payloadText = parts.joinToString("\n")
                    val res = api.ingestTextOrUrl(
                        rawText = payloadText,
                        userNote = note,
                        collectionId = colId,
                        connector = "android_share",
                        appendOnDup = note.isNotBlank(),
                    )
                    if (res.ok) {
                        if (res.deduplicated) {
                            dupCount++
                            if (res.noteAppended) appendedCount++
                            if (res.existingTitle.isNotBlank()) lastDupTitle = res.existingTitle
                        } else {
                            okCount++
                        }
                    } else {
                        store.enqueueOffline(
                            OfflineQueueEntry(
                                serverId = selectedServer,
                                id = UUID.randomUUID().toString(),
                                kind = "text",
                                rawText = payloadText,
                                userNote = note,
                                collectionId = colId,
                                localFilePath = "",
                                filename = "",
                                mimeType = "text/plain",
                                durationSec = 0.0,
                                createdAtMs = System.currentTimeMillis(),
                            )
                        )
                        queuedCount++
                    }
                }
                if (queuedCount > 0) OfflineSyncWorker.scheduleNow(applicationContext)
                withContext(Dispatchers.Main) {
                    val msg = when {
                        extractedWeChatLinks.size == 1 && queuedCount == 0 && dupCount == 1 && appendedCount == 1 ->
                            "📌 该链接已收藏过，已自动追加备注！"
                        extractedWeChatLinks.size == 1 && queuedCount == 0 && dupCount == 1 ->
                            "⚠️ 已收藏过《${lastDupTitle.ifBlank { "同链接" }}》"
                        extractedWeChatLinks.size == 1 && okCount == 1 ->
                            "✅ 已自动提取链接并收藏，AI 后台解析中！"
                        queuedCount == 0 ->
                            buildString {
                                append("✅ 已提取并收藏 $okCount 条链接")
                                if (dupCount > 0) append("（$dupCount 条已存在）")
                            }
                        okCount > 0 ->
                            "✅ 成功 $okCount 条，另有 $queuedCount 条已加入离线续传队列"
                        else ->
                            "📡 网络受限，已暂存 $queuedCount 条链接，联网后自动补发"
                    }
                    Toast.makeText(this@ShareReceiveActivity, msg, Toast.LENGTH_LONG).show()
                    finish()
                }
            } else if (sharedUris.isNotEmpty()) {
                var okCount = 0
                var queuedCount = 0
                val combinedNote = listOf(note, sharedText).filter { it.isNotBlank() }.joinToString("\n")
                for (uri in sharedUris) {
                    val fname = queryDisplayName(uri) ?: "share_${System.currentTimeMillis()}"
                    val mime = runCatching { contentResolver.getType(uri) }.getOrNull() ?: "application/octet-stream"
                    val staged = copyUriToFile(uri, File(store.offlineQueueDir, "${UUID.randomUUID()}.upload"))
                    if (staged == null) continue
                    val res = api.ingestMediaFile(staged, fname, mime, userNote = combinedNote, collectionId = colId, connector = "android_share")
                    if (res.ok) {
                        runCatching { staged.delete() }
                        okCount++
                    } else {
                        store.enqueueOffline(
                            OfflineQueueEntry(
                                serverId = selectedServer,
                                id = UUID.randomUUID().toString(),
                                kind = "media",
                                rawText = "",
                                userNote = combinedNote,
                                collectionId = colId,
                                localFilePath = staged.absolutePath,
                                filename = fname,
                                mimeType = mime,
                                durationSec = 0.0,
                                createdAtMs = System.currentTimeMillis(),
                            )
                        )
                        queuedCount++
                    }
                }
                if (queuedCount > 0) OfflineSyncWorker.scheduleNow(applicationContext)
                withContext(Dispatchers.Main) {
                    val msg = when {
                        okCount + queuedCount < sharedUris.size -> "已接收 ${okCount + queuedCount} 个文件，其他文件不可读或超过 20 MB"
                        queuedCount == 0 -> "✅ 已收藏 $okCount 个文件，AI 正在后台解析！"
                        okCount > 0 -> "✅ 成功 $okCount 个，另有 $queuedCount 个已加入离线队列自动续传"
                        else -> "📡 断网已暂存 $queuedCount 个文件，联网后自动补发"
                    }
                    Toast.makeText(this@ShareReceiveActivity, msg, Toast.LENGTH_LONG).show()
                    finish()
                }
            } else {
                val res = api.ingestTextOrUrl(
                    rawText = sharedText,
                    userNote = note,
                    collectionId = colId,
                    connector = "android_share",
                    appendOnDup = note.isNotBlank(),
                )
                if (res.ok) {
                    withContext(Dispatchers.Main) {
                        val msg = when {
                            res.deduplicated && res.noteAppended -> "📌 该链接已收藏过，已自动追加备注！"
                            res.deduplicated -> "⚠️ 已收藏过《${res.existingTitle.ifBlank { "同链接" }}》"
                            else -> "✅ 已收藏到 EchoBox，AI 后台解析中！"
                        }
                        Toast.makeText(this@ShareReceiveActivity, msg, Toast.LENGTH_SHORT).show()
                        finish()
                    }
                } else {
                    store.enqueueOffline(
                        OfflineQueueEntry(
                                serverId = selectedServer,
                            id = UUID.randomUUID().toString(),
                            kind = "text",
                            rawText = sharedText,
                            userNote = note,
                            collectionId = colId,
                            localFilePath = "",
                            filename = "",
                            mimeType = "text/plain",
                            durationSec = 0.0,
                            createdAtMs = System.currentTimeMillis(),
                        )
                    )
                    OfflineSyncWorker.scheduleNow(applicationContext)
                    withContext(Dispatchers.Main) {
                        Toast.makeText(this@ShareReceiveActivity, "📡 网络受限，已加入离线续传队列，联网后自动入库", Toast.LENGTH_LONG).show()
                        finish()
                    }
                }
            }
        }
    }

    private fun copyUriToFile(uri: Uri, dest: File): File? {
        if (uri.scheme != "content" || dest.parentFile != store.offlineQueueDir) return null
        var complete = false
        try {
            val stream = contentResolver.openInputStream(uri) ?: return null
            stream.use { input ->
                FileOutputStream(dest).use { output ->
                    val buffer = ByteArray(64 * 1024)
                    var total = 0L
                    while (true) {
                        val n = input.read(buffer)
                        if (n <= 0) break
                        total += n
                        if (total > 20L * 1024 * 1024) return null
                        output.write(buffer, 0, n)
                    }
                }
            }
            complete = dest.isFile && dest.length() > 0
            return dest.takeIf { complete }
        } catch (_: Exception) {
            return null
        } finally {
            if (!complete) dest.delete()
        }
    }

    private fun queryDisplayName(uri: Uri): String? {
        return runCatching {
            contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                if (c.moveToFirst()) c.getString(0) else null
            }
        }.getOrNull()
    }
}
