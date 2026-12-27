package com.echobox.app

import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.ImageDecoder
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Process
import android.provider.OpenableColumns
import android.view.HapticFeedbackConstants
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
import com.echobox.app.data.ServerProfile
import com.echobox.app.data.ServerTrust
import com.echobox.app.data.ShareUploadCoordinator
import com.echobox.app.util.ExtractedShareLink
import com.echobox.app.util.WeChatZipHelper
import com.echobox.app.util.WeChatZipPreview
import com.echobox.app.worker.OfflineSyncWorker
import com.google.android.material.chip.Chip
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.io.FileOutputStream
import java.util.UUID

class ShareReceiveActivity : AppCompatActivity() {

    private data class ShareUriMeta(
        val uri: Uri,
        val displayName: String,
        val mimeType: String,
        val sizeBytes: Long,
        val hasReadGrant: Boolean,
    )

    private data class PreparedPreview(
        val validMetas: List<ShareUriMeta>,
        val oversizedCount: Int,
        val thumbs: List<Bitmap>,
        val zipPreview: WeChatZipPreview?,
        val stagedZipFile: File?,
    )

    private var selectedServer = ""
    private var selectedProfile: ServerProfile? = null
    private var ready = false
    private lateinit var store: ServerConfigStore
    private lateinit var api: EchoBoxApiClient

    private var sharedText: String = ""
    private var sharedUris: List<ShareUriMeta> = emptyList()
    private var extractedWeChatLinks: List<ExtractedShareLink> = emptyList()
    private var extractedWeChatProse: String = ""
    private var collections: List<CollectionItem> = emptyList()
    private var preStagedZipFile: File? = null
    private var shareSessionGen: Long = 0L
    private var previewJob: Job? = null

    private lateinit var tvPreview: TextView
    private lateinit var tvStatus: TextView
    private lateinit var etNote: EditText
    private lateinit var spCollection: Spinner
    private lateinit var btnSubmit: Button

    private val isQuickShare: Boolean
        get() = componentName?.className?.endsWith("QuickShareAlias") == true

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        store = ServerConfigStore.getInstance(this)
        if (!store.storageAvailable) {
            Toast.makeText(this, "安全存储暂不可用，请稍后重试", Toast.LENGTH_LONG).show()
            finish()
            return
        }

        val bioLocked = store.biometricLockEnabled
        if (!bioLocked) {
            warmConnectionAsync(store.getActiveServer())
            if (isQuickShare || store.autoSubmitShareEnabled) {
                runQuickShareInstant(intent)
                return
            }
        }

        setContentView(R.layout.activity_share_receive)

        if (bioLocked) {
            window.addFlags(android.view.WindowManager.LayoutParams.FLAG_SECURE)
            findViewById<View>(android.R.id.content).visibility = View.INVISIBLE
            val auth = androidx.biometric.BiometricManager.Authenticators.BIOMETRIC_WEAK or
                androidx.biometric.BiometricManager.Authenticators.DEVICE_CREDENTIAL
            val prompt = androidx.biometric.BiometricPrompt(
                this,
                androidx.core.content.ContextCompat.getMainExecutor(this),
                object : androidx.biometric.BiometricPrompt.AuthenticationCallback() {
                    override fun onAuthenticationSucceeded(result: androidx.biometric.BiometricPrompt.AuthenticationResult) {
                        if (!isFinishing && !isDestroyed) {
                            warmConnectionAsync(store.getActiveServer())
                            prepareShare()
                        }
                    }

                    override fun onAuthenticationError(errorCode: Int, errString: CharSequence) {
                        finish()
                    }
                },
            )
            prompt.authenticate(
                androidx.biometric.BiometricPrompt.PromptInfo.Builder()
                    .setTitle("解锁后分享至 EchoBox")
                    .setAllowedAuthenticators(auth)
                    .build()
            )
        } else {
            prepareShare()
        }
    }

    override fun onDestroy() {
        previewJob?.cancel()
        cleanupPreStagedZip()
        super.onDestroy()
    }

    private fun warmConnectionAsync(profile: ServerProfile) {
        val scope = (applicationContext as? EchoBoxApp)?.appScope ?: lifecycleScope
        scope.launch(Dispatchers.IO) {
            EchoBoxApiClient(store, profile).warmConnection()
        }
    }

    private fun runQuickShareInstant(i: Intent?) {
        if (i == null || i.action !in setOf(Intent.ACTION_SEND, Intent.ACTION_SEND_MULTIPLE)) {
            finish()
            return
        }
        val srv = store.getActiveServer()
        if (ServerTrust.isPlaceholder(srv.baseUrl) || srv.accessToken.isBlank()) {
            Toast.makeText(this, "请先打开 EchoBox 配置服务器与 ACCESS_TOKEN", Toast.LENGTH_LONG).show()
            startActivity(Intent(this, NativeSettingsActivity::class.java))
            finish()
            return
        }

        val rawText = extractSharedText(i)
        val rawUris = extractRawUris(i)
        if (rawText.isBlank() && rawUris.isEmpty()) {
            Toast.makeText(this, "未检测到可收藏的链接、文字或文件", Toast.LENGTH_SHORT).show()
            finish()
            return
        }

        lifecycleScope.launch(Dispatchers.IO) {
            val batchId = UUID.randomUUID().toString()
            val nowMs = System.currentTimeMillis()
            val entries = mutableListOf<OfflineQueueEntry>()
            var skippedCount = 0

            // A provider may disclose MIME metadata without granting read access.
            val validMetas = mutableListOf<ShareUriMeta>()
            for (uri in rawUris) {
                if (uri.scheme != "content") continue
                val meta = resolveUriMeta(uri)
                if (meta == null || !meta.hasReadGrant) {
                    withContext(Dispatchers.Main) {
                        setContentView(R.layout.activity_share_receive)
                        prepareShare()
                    }
                    return@launch
                }
                validMetas.add(meta)
            }
            val usableMetas = mutableListOf<ShareUriMeta>()
            for (meta in validMetas) {
                if (meta.sizeBytes > ShareUploadCoordinator.MAX_UPLOAD_BYTES) {
                    skippedCount++
                } else {
                    usableMetas.add(meta)
                }
            }

            if (usableMetas.size == 1 && WeChatZipHelper.looksLikeZipCandidate(usableMetas[0].displayName, usableMetas[0].mimeType)) {
                val meta = usableMetas[0]
                val copy = copyUriRawToQueue(meta.uri)
                if (copy is CopyResult.Success) {
                    val stagedZip = copy.file
                    val zipPreview = WeChatZipHelper.inspectStagedZip(stagedZip, meta.displayName)
                    when {
                        zipPreview.isChatExport && zipPreview.mode == "urls" && zipPreview.links.isNotEmpty() -> {
                            runCatching { stagedZip.delete() }
                            entries.addAll(buildWeChatLinkEntries(zipPreview.links, zipPreview.extraProse, "", "", srv.id, batchId, nowMs))
                        }
                        zipPreview.isChatExport && zipPreview.mode == "chat_text" && zipPreview.chatText.isNotBlank() -> {
                            runCatching { stagedZip.delete() }
                            val combined = WeChatZipHelper.truncateChatText(
                                listOf(rawText, zipPreview.chatText).filter { it.isNotBlank() }.distinct().joinToString("\n")
                            )
                            entries.add(buildTextEntry(combined, "", "", srv.id, batchId, nowMs))
                        }
                        else -> {
                            entries.add(
                                OfflineQueueEntry(
                                    id = UUID.randomUUID().toString(),
                                    kind = "media",
                                    rawText = "",
                                    userNote = rawText,
                                    collectionId = "",
                                    localFilePath = stagedZip.absolutePath,
                                    filename = meta.displayName,
                                    mimeType = meta.mimeType,
                                    durationSec = 0.0,
                                    createdAtMs = nowMs,
                                    serverId = srv.id,
                                    batchId = batchId,
                                )
                            )
                        }
                    }
                } else {
                    skippedCount++
                }
            } else if (usableMetas.isNotEmpty()) {
                val stagedResults = coroutineScope {
                    usableMetas.map { meta ->
                        async {
                            ShareUploadCoordinator.stageAndCompressUri(
                                this@ShareReceiveActivity,
                                meta.uri,
                                meta.displayName,
                                meta.mimeType,
                            )
                        }
                    }.awaitAll()
                }
                for (staged in stagedResults) {
                    if (staged == null) {
                        skippedCount++
                        continue
                    }
                    entries.add(
                        OfflineQueueEntry(
                            id = UUID.randomUUID().toString(),
                            kind = "media",
                            rawText = "",
                            userNote = rawText,
                            collectionId = "",
                            localFilePath = staged.file.absolutePath,
                            filename = staged.filename,
                            mimeType = staged.mimeType,
                            durationSec = 0.0,
                            createdAtMs = nowMs,
                            serverId = srv.id,
                            batchId = batchId,
                        )
                    )
                }
            } else if (rawText.isNotBlank()) {
                entries.add(buildTextEntry(WeChatZipHelper.truncateChatText(rawText), "", "", srv.id, batchId, nowMs))
            }

            if (entries.isEmpty()) {
                withContext(Dispatchers.Main) {
                    val msg = if (skippedCount > 0) "文件不可读或超过 20 MB，无法收藏" else "未检测到可收藏的内容"
                    Toast.makeText(this@ShareReceiveActivity, msg, Toast.LENGTH_LONG).show()
                    finish()
                }
                return@launch
            }

            val savedOk = store.enqueueAll(entries, srv)

            if (!savedOk) {
                entries.forEach { e -> if (e.localFilePath.isNotBlank()) runCatching { File(e.localFilePath).delete() } }
                withContext(Dispatchers.Main) {
                    Toast.makeText(this@ShareReceiveActivity, "保存失败或服务器已切换，请重试", Toast.LENGTH_LONG).show()
                    finish()
                }
                return@launch
            }

            ShareUploadCoordinator.kick(applicationContext)
            OfflineSyncWorker.scheduleNow(applicationContext, replace = true)
            val online = isNetworkConnected()

            withContext(Dispatchers.Main) {
                performConfirmHaptic()
                val msg = when {
                    skippedCount > 0 -> "⚡ 已秒存 ${entries.size} 项（$skippedCount 个文件不可读或超 20 MB）"
                    !online -> "📡 已离线秒存，联网后自动同步"
                    entries.size > 1 -> "⚡ 已秒存 ${entries.size} 项，后台极速同步中"
                    else -> "⚡ 已秒存，后台极速同步中"
                }
                Toast.makeText(this@ShareReceiveActivity, msg, Toast.LENGTH_SHORT).show()
                finish()
            }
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

        setupDirectiveChips()

        findViewById<View>(R.id.shareBackdrop).setOnClickListener { finish() }
        findViewById<Button>(R.id.btnShareCancel).setOnClickListener { finish() }
        btnSubmit.setOnClickListener { submitSharedPayload() }

        parseIncomingIntent(intent)
        populateCollectionsCacheFirst(srv)
    }

    private fun setupDirectiveChips() {
        val pairs = listOf(
            R.id.chipDirectiveDeep to "#深度",
            R.id.chipDirectiveTodo to "#待办",
            R.id.chipDirectiveCritique to "#批判",
            R.id.chipDirectiveTldr to "#省流",
        )
        for ((id, directive) in pairs) {
            findViewById<Chip?>(id)?.setOnClickListener { view ->
                val chip = view as Chip
                toggleDirectiveInNote(directive, chip.isChecked)
            }
        }
    }

    private fun toggleDirectiveInNote(directive: String, enabled: Boolean) {
        val current = etNote.text?.toString().orEmpty()
        val tokens = current.trim().split(Regex("\\s+")).filter { it.isNotBlank() }.toMutableList()
        val updated = if (enabled) {
            if (directive !in tokens) tokens.add(0, directive)
            tokens.joinToString(" ") + " "
        } else {
            tokens.removeAll { it == directive }
            tokens.joinToString(" ")
        }
        etNote.setText(updated)
        etNote.setSelection(updated.length)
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
        val gen = ++shareSessionGen
        previewJob?.cancel()
        cleanupPreStagedZip()

        extractedWeChatLinks = emptyList()
        extractedWeChatProse = ""
        sharedUris = emptyList()
        val row = findViewById<LinearLayout>(R.id.shareImagesRow)
        row.removeAllViews()
        findViewById<View>(R.id.shareImagesScroll).visibility = View.GONE

        sharedText = extractSharedText(i)
        val rawUris = extractRawUris(i)

        if (sharedText.isBlank() && rawUris.isEmpty()) {
            Toast.makeText(this, "未检测到可收藏的链接、文字或文件", Toast.LENGTH_SHORT).show()
            finish()
            return
        }

        if (rawUris.isEmpty()) {
            btnSubmit.isEnabled = true
            tvPreview.text = sharedText
            return
        }

        btnSubmit.isEnabled = false
        tvPreview.text = if (rawUris.size == 1) "⏳ 正在读取分享内容…" else "⏳ 正在读取 ${rawUris.size} 个分享文件…"
        val thumbPx = (72 * resources.displayMetrics.density).toInt().coerceAtLeast(48)

        previewJob = lifecycleScope.launch(Dispatchers.IO) {
            val prepared = preparePreviewOffMain(rawUris, thumbPx)
            withContext(Dispatchers.Main) {
                if (gen != shareSessionGen || isFinishing || isDestroyed) {
                    prepared.thumbs.forEach { runCatching { it.recycle() } }
                    prepared.stagedZipFile?.let { runCatching { it.delete() } }
                    return@withContext
                }

                btnSubmit.isEnabled = true
                sharedUris = prepared.validMetas
                preStagedZipFile = prepared.stagedZipFile

                if (prepared.validMetas.isEmpty() && sharedText.isBlank()) {
                    prepared.thumbs.forEach { runCatching { it.recycle() } }
                    val msg = if (prepared.oversizedCount > 0) "所选文件超过 20 MB 限制" else "未检测到可读的分享文件"
                    Toast.makeText(this@ShareReceiveActivity, msg, Toast.LENGTH_LONG).show()
                    finish()
                    return@withContext
                }

                if (prepared.thumbs.isNotEmpty()) {
                    row.removeAllViews()
                    for (bmp in prepared.thumbs) {
                        val iv = ImageView(this@ShareReceiveActivity).apply {
                            layoutParams = LinearLayout.LayoutParams(thumbPx, thumbPx).apply { marginEnd = 14 }
                            scaleType = ImageView.ScaleType.CENTER_CROP
                            setImageBitmap(bmp)
                        }
                        row.addView(iv)
                    }
                    findViewById<View>(R.id.shareImagesScroll).visibility = View.VISIBLE
                }

                val zipPreview = prepared.zipPreview
                if (zipPreview != null && zipPreview.isChatExport) {
                    applyWeChatZipPreview(zipPreview, prepared.validMetas.firstOrNull()?.displayName.orEmpty())
                } else if (prepared.validMetas.isNotEmpty()) {
                    val fileSummary = prepared.validMetas.joinToString("、") { it.displayName }
                    val oversizeSuffix = if (prepared.oversizedCount > 0) "\n（另有 ${prepared.oversizedCount} 个文件超 20 MB 已忽略）" else ""
                    tvPreview.text = if (sharedText.isNotBlank()) {
                        "📎 共 ${prepared.validMetas.size} 个文件（$fileSummary）\n$sharedText$oversizeSuffix"
                    } else {
                        "📎 共 ${prepared.validMetas.size} 个文件：$fileSummary$oversizeSuffix"
                    }
                } else {
                    tvPreview.text = sharedText
                }
            }
        }
    }

    private fun preparePreviewOffMain(rawUris: List<Uri>, thumbPx: Int): PreparedPreview {
        val validMetas = mutableListOf<ShareUriMeta>()
        var oversizedCount = 0
        for (uri in rawUris) {
            val meta = resolveUriMeta(uri) ?: continue
            if (meta.sizeBytes > ShareUploadCoordinator.MAX_UPLOAD_BYTES) {
                oversizedCount++
            } else {
                validMetas.add(meta)
            }
        }

        val thumbs = mutableListOf<Bitmap>()
        for (meta in validMetas.take(6)) {
            if (meta.mimeType.startsWith("image/")) {
                decodeThumbnail(meta.uri, thumbPx)?.let { thumbs.add(it) }
            }
        }

        var zipPreview: WeChatZipPreview? = null
        var stagedZip: File? = null
        if (validMetas.size == 1) {
            val single = validMetas[0]
            if (WeChatZipHelper.looksLikeZipCandidate(single.displayName, single.mimeType)) {
                when (val copy = copyUriRawToQueue(single.uri)) {
                    is CopyResult.Success -> {
                        val preview = WeChatZipHelper.inspectStagedZip(copy.file, single.displayName)
                        zipPreview = preview
                        if (preview.isChatExport && preview.mode in setOf("urls", "chat_text")) {
                            runCatching { copy.file.delete() }
                        } else {
                            stagedZip = copy.file
                        }
                    }
                    CopyResult.TooLarge -> {
                        validMetas.clear()
                        oversizedCount++
                    }
                    CopyResult.Failed -> {
                        zipPreview = WeChatZipHelper.inspectWeChatZip(contentResolver, single.uri, single.displayName)
                    }
                }
            }
        }

        return PreparedPreview(validMetas, oversizedCount, thumbs, zipPreview, stagedZip)
    }

    private fun applyWeChatZipPreview(preview: WeChatZipPreview, filename: String) {
        when (preview.mode) {
            "urls" -> {
                extractedWeChatLinks = preview.links
                extractedWeChatProse = preview.extraProse
                sharedUris = emptyList()
                cleanupPreStagedZip()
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
                sharedText = WeChatZipHelper.truncateChatText(
                    listOf(sharedText, preview.chatText)
                        .filter { it.isNotBlank() }
                        .distinct()
                        .joinToString("\n")
                )
                sharedUris = emptyList()
                cleanupPreStagedZip()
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

    private fun populateCollectionsCacheFirst(srv: ServerProfile) {
        bindCollectionSpinner(emptyList())
        lifecycleScope.launch(Dispatchers.IO) {
            val cached = api.loadCachedCollections(srv)
            if (cached.isNotEmpty()) {
                withContext(Dispatchers.Main) {
                    if (!isFinishing && !isDestroyed && selectedProfile == srv) {
                        bindCollectionSpinner(cached)
                    }
                }
            }
            val fresh = api.fetchCollections()
            withContext(Dispatchers.Main) {
                if (!isFinishing && !isDestroyed && selectedProfile == srv && fresh != collections) {
                    bindCollectionSpinner(fresh)
                }
            }
        }
    }

    private fun bindCollectionSpinner(newCols: List<CollectionItem>) {
        val prevIdx = spCollection.selectedItemPosition - 1
        val prevId = if (prevIdx in collections.indices) collections[prevIdx].id else ""
        collections = newCols
        val names = listOf("（不指定专题）") + newCols.map { "🏷️ ${it.name}" }
        spCollection.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            names,
        )
        if (prevId.isNotBlank()) {
            val restoredIdx = newCols.indexOfFirst { it.id == prevId }
            if (restoredIdx >= 0) spCollection.setSelection(restoredIdx + 1)
        }
    }

    private fun submitSharedPayload() {
        val srv = selectedProfile
        if (srv == null || srv != store.getActiveServer()) {
            Toast.makeText(this, "服务器配置已变化，请重新分享", Toast.LENGTH_LONG).show()
            finish()
            return
        }
        if (ServerTrust.isPlaceholder(srv.baseUrl) || srv.accessToken.isBlank()) {
            Toast.makeText(this, "请先打开 EchoBox 配置服务器与 ACCESS_TOKEN", Toast.LENGTH_LONG).show()
            startActivity(Intent(this, NativeSettingsActivity::class.java))
            finish()
            return
        }

        val note = etNote.text?.toString()?.trim().orEmpty()
        val colIdx = spCollection.selectedItemPosition - 1
        val colId = if (colIdx in collections.indices) collections[colIdx].id else ""

        // Snapshot mutable UI state on Main before handing off to IO
        val linksSnap = extractedWeChatLinks
        val proseSnap = extractedWeChatProse
        val urisSnap = sharedUris
        val textSnap = sharedText
        val zipFileSnap = preStagedZipFile
        preStagedZipFile = null // Transfer ownership to submit pipeline

        btnSubmit.isEnabled = false
        tvStatus.visibility = View.VISIBLE
        tvStatus.text = "⚡ 正在极速入队…"

        lifecycleScope.launch(Dispatchers.IO) {
            val batchId = UUID.randomUUID().toString()
            val nowMs = System.currentTimeMillis()
            val entries = mutableListOf<OfflineQueueEntry>()
            var skippedCount = 0

            if (linksSnap.isNotEmpty()) {
                entries.addAll(buildWeChatLinkEntries(linksSnap, proseSnap, note, colId, srv.id, batchId, nowMs))
            } else if (urisSnap.isNotEmpty()) {
                val combinedNote = listOf(note, textSnap).filter { it.isNotBlank() }.joinToString("\n")
                if (urisSnap.size == 1 && zipFileSnap != null && zipFileSnap.isFile && zipFileSnap.length() > 0L) {
                    val meta = urisSnap[0]
                    entries.add(
                        OfflineQueueEntry(
                            id = UUID.randomUUID().toString(),
                            kind = "media",
                            rawText = "",
                            userNote = combinedNote,
                            collectionId = colId,
                            localFilePath = zipFileSnap.absolutePath,
                            filename = meta.displayName,
                            mimeType = meta.mimeType,
                            durationSec = 0.0,
                            createdAtMs = nowMs,
                            serverId = srv.id,
                            batchId = batchId,
                        )
                    )
                } else {
                    zipFileSnap?.let { runCatching { it.delete() } }
                    val stagedList = coroutineScope {
                        urisSnap.map { meta ->
                            async {
                                ShareUploadCoordinator.stageAndCompressUri(
                                    this@ShareReceiveActivity,
                                    meta.uri,
                                    meta.displayName,
                                    meta.mimeType,
                                )
                            }
                        }.awaitAll()
                    }
                    for (staged in stagedList) {
                        if (staged == null) {
                            skippedCount++
                            continue
                        }
                        entries.add(
                            OfflineQueueEntry(
                                id = UUID.randomUUID().toString(),
                                kind = "media",
                                rawText = "",
                                userNote = combinedNote,
                                collectionId = colId,
                                localFilePath = staged.file.absolutePath,
                                filename = staged.filename,
                                mimeType = staged.mimeType,
                                durationSec = 0.0,
                                createdAtMs = nowMs,
                                serverId = srv.id,
                                batchId = batchId,
                            )
                        )
                    }
                }
            } else if (textSnap.isNotBlank()) {
                entries.add(buildTextEntry(WeChatZipHelper.truncateChatText(textSnap), note, colId, srv.id, batchId, nowMs))
            }

            if (entries.isEmpty()) {
                withContext(Dispatchers.Main) {
                    val msg = if (skippedCount > 0) "文件不可读或超过 20 MB，无法收藏" else "没有可保存的内容"
                    Toast.makeText(this@ShareReceiveActivity, msg, Toast.LENGTH_LONG).show()
                    finish()
                }
                return@launch
            }

            val committed = store.enqueueAll(entries, srv)

            if (!committed) {
                entries.forEach { e -> if (e.localFilePath.isNotBlank()) runCatching { File(e.localFilePath).delete() } }
                withContext(Dispatchers.Main) {
                    Toast.makeText(this@ShareReceiveActivity, "保存失败或服务器配置已变化，请重试", Toast.LENGTH_LONG).show()
                    finish()
                }
                return@launch
            }

            // Fire-and-forget application-scoped upload + expedited WorkManager backup: ZERO network wait!
            ShareUploadCoordinator.kick(applicationContext)
            OfflineSyncWorker.scheduleNow(applicationContext, replace = true)
            val online = isNetworkConnected()

            withContext(Dispatchers.Main) {
                performConfirmHaptic()
                val msg = when {
                    skippedCount > 0 -> "⚡ 已保存 ${entries.size} 项（$skippedCount 个文件不可读或超 20 MB），后台极速同步"
                    !online -> "📡 已离线保存，联网后自动同步"
                    entries.size > 1 -> "⚡ 已保存 ${entries.size} 项，后台极速同步"
                    else -> "⚡ 已保存，后台极速同步"
                }
                Toast.makeText(this@ShareReceiveActivity, msg, Toast.LENGTH_SHORT).show()
                finish()
            }
        }
    }

    private fun extractSharedText(i: Intent): String {
        val subject = i.getStringExtra(Intent.EXTRA_SUBJECT).orEmpty().trim()
        val extraText = i.getStringExtra(Intent.EXTRA_TEXT).orEmpty().trim()
        return listOf(subject, extraText)
            .filter { it.isNotBlank() }
            .distinct()
            .joinToString("\n")
            .trim()
    }

    private fun extractRawUris(i: Intent): List<Uri> {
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
        return uris
    }

    private fun resolveUriMeta(uri: Uri): ShareUriMeta? {
        // Reject file:// paths, our own FileProvider, or inaccessible URIs supplied by other apps
        if (uri.scheme != "content" || uri.authority.isNullOrBlank() || uri.authority == "$packageName.fileprovider") {
            return null
        }
        val mime = runCatching { contentResolver.getType(uri) }.getOrNull()
        val permitted = checkUriPermission(
            uri,
            Process.myPid(),
            Process.myUid(),
            Intent.FLAG_GRANT_READ_URI_PERMISSION,
        ) == PackageManager.PERMISSION_GRANTED
        if (!permitted && mime == null) return null

        var displayName: String? = null
        var sizeBytes = -1L
        runCatching {
            contentResolver.query(
                uri,
                arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE),
                null,
                null,
                null,
            )?.use { c ->
                if (c.moveToFirst()) {
                    val nameIdx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    val sizeIdx = c.getColumnIndex(OpenableColumns.SIZE)
                    if (nameIdx >= 0 && !c.isNull(nameIdx)) displayName = c.getString(nameIdx)
                    if (sizeIdx >= 0 && !c.isNull(sizeIdx)) sizeBytes = c.getLong(sizeIdx)
                }
            }
        }

        return ShareUriMeta(
            uri = uri,
            displayName = displayName?.takeIf { it.isNotBlank() } ?: "share_${System.currentTimeMillis()}",
            mimeType = mime?.takeIf { it.isNotBlank() } ?: "application/octet-stream",
            sizeBytes = sizeBytes,
            hasReadGrant = permitted,
        )
    }

    private fun decodeThumbnail(uri: Uri, targetPx: Int): Bitmap? {
        return runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                val source = ImageDecoder.createSource(contentResolver, uri)
                ImageDecoder.decodeBitmap(source) { decoder, info, _ ->
                    val w = info.size.width.coerceAtLeast(1)
                    val h = info.size.height.coerceAtLeast(1)
                    val scale = maxOf(targetPx.toFloat() / w, targetPx.toFloat() / h).coerceAtMost(1f)
                    decoder.setTargetSize(
                        (w * scale).toInt().coerceAtLeast(1),
                        (h * scale).toInt().coerceAtLeast(1),
                    )
                }
            } else {
                val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                contentResolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, bounds) }
                val minDim = minOf(bounds.outWidth, bounds.outHeight)
                if (minDim <= 0) return@runCatching null
                var sample = 1
                while (minDim / (sample * 2) >= targetPx) sample *= 2
                val opts = BitmapFactory.Options().apply { inSampleSize = sample }
                contentResolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, opts) }
            }
        }.getOrNull()
    }

    private sealed class CopyResult {
        data class Success(val file: File) : CopyResult()
        object TooLarge : CopyResult()
        object Failed : CopyResult()
    }

    private fun copyUriRawToQueue(uri: Uri): CopyResult {
        if (uri.scheme != "content") return CopyResult.Failed
        val dest = File(store.offlineQueueDir, "${UUID.randomUUID()}.upload")
        var complete = false
        try {
            val stream = contentResolver.openInputStream(uri) ?: return CopyResult.Failed
            stream.use { input ->
                FileOutputStream(dest).use { output ->
                    val buf = ByteArray(64 * 1024)
                    var total = 0L
                    while (true) {
                        val n = input.read(buf)
                        if (n <= 0) break
                        total += n
                        if (total > ShareUploadCoordinator.MAX_UPLOAD_BYTES) return CopyResult.TooLarge
                        output.write(buf, 0, n)
                    }
                }
            }
            complete = dest.isFile && dest.length() > 0L
            return if (complete) CopyResult.Success(dest) else CopyResult.Failed
        } catch (_: Exception) {
            return CopyResult.Failed
        } finally {
            if (!complete) runCatching { dest.delete() }
        }
    }

    private fun buildWeChatLinkEntries(
        links: List<ExtractedShareLink>,
        extraProse: String,
        note: String,
        colId: String,
        serverId: String,
        batchId: String,
        nowMs: Long,
    ): List<OfflineQueueEntry> = links.mapIndexed { idx, item ->
        val parts = mutableListOf<String>()
        if (item.title.isNotBlank() && !item.url.contains(item.title)) {
            parts.add(item.title)
        }
        parts.add(item.url)
        if (idx == 0 && links.size == 1 && extraProse.isNotBlank()) {
            parts.add(extraProse)
        }
        buildTextEntry(
            rawText = WeChatZipHelper.truncateChatText(parts.joinToString("\n")),
            note = note,
            colId = colId,
            serverId = serverId,
            batchId = batchId,
            nowMs = nowMs,
        )
    }

    private fun buildTextEntry(
        rawText: String,
        note: String,
        colId: String,
        serverId: String,
        batchId: String,
        nowMs: Long,
    ): OfflineQueueEntry = OfflineQueueEntry(
        id = UUID.randomUUID().toString(),
        kind = "text",
        rawText = rawText,
        userNote = note,
        collectionId = colId,
        localFilePath = "",
        filename = "",
        mimeType = "text/plain",
        durationSec = 0.0,
        createdAtMs = nowMs,
        serverId = serverId,
        batchId = batchId,
    )

    private fun isNetworkConnected(): Boolean = runCatching {
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val caps = cm.getNetworkCapabilities(cm.activeNetwork)
        caps?.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) == true
    }.getOrDefault(true)

    private fun performConfirmHaptic() {
        val code = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            HapticFeedbackConstants.CONFIRM
        } else {
            HapticFeedbackConstants.VIRTUAL_KEY
        }
        runCatching { window?.decorView?.performHapticFeedback(code) }
    }

    private fun cleanupPreStagedZip() {
        val f = preStagedZipFile
        preStagedZipFile = null
        if (f != null) runCatching { f.delete() }
    }
}
