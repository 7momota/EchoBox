package com.echobox.app.util

import android.content.ContentResolver
import android.content.Context
import android.net.Uri
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.InputStream
import java.nio.charset.Charset
import java.util.zip.ZipEntry
import java.util.zip.ZipException
import java.util.zip.ZipFile
import java.util.zip.ZipInputStream

data class ExtractedShareLink(
    val title: String,
    val url: String,
)

data class WeChatZipPreview(
    val isChatExport: Boolean = false,
    val mode: String = "none", // "urls" | "chat_text" | "server_unpack" | "none"
    val links: List<ExtractedShareLink> = emptyList(),
    val chatText: String = "",
    val extraProse: String = "",
    val attachmentCount: Int = 0,
)

object WeChatZipHelper {

    const val MAX_ENTRIES = 100
    const val MAX_TOTAL_UNCOMPRESSED_BYTES = 35L * 1024L * 1024L
    const val MAX_CHAT_TXT_BYTES = 512 * 1024
    const val MAX_CHAT_TEXT_CHARS = 95_000

    private const val STREAM_BUFFER_BYTES = 64 * 1024
    private const val TRUNCATION_SUFFIX = "\n…（聊天记录过长已自动截断）"

    private val GB18030: Charset by lazy { Charset.forName("GB18030") }

    private val URL_REGEX = Regex("""https?://[^\s<>"'\]）【】《》「」，。！？；、\u4e00-\u9fff]+""", RegexOption.IGNORE_CASE)
    private val LINK_PREFIX_REGEX = Regex(
        """^[·•\-\*\s]*(?:\[(?:链接|文章|视频|小程序|分享|网页|音乐|链接卡片)\]\s*)+""",
        RegexOption.IGNORE_CASE,
    )
    private val PLACEHOLDER_REGEX = Regex(
        """^[·•\-\*\s]*(?:\[(?:图片|文件|语音|视频|动画表情|表情|位置|名片|通话|合并转发|聊天记录|系统消息)\][^/\r\n]{0,40})+$"""
    )
    private val TIMESTAMP_HEADER_REGEX = Regex(
        """^(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*)?\d{1,2}:\d{2}(?::\d{2})?$"""
    )
    private val SENDER_HEADER_REGEX = Regex(
        """^[^\r\n:：]{1,32}\s+\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?[:：]?$"""
    )
    private val NON_ARCHIVE_EXTS = setOf("docx", "xlsx", "pptx", "odt", "ods", "odp", "epub", "apk", "jar")
    private val CHAT_TXT_NAMES = setOf("聊天记录.txt", "chat_history.txt", "chathistory.txt", "chat.txt", "messages.txt")
    private const val TRAILING_PUNCT = ".,;!?，。；！？）】》'\""

    fun looksLikeZipCandidate(filename: String, mimeType: String): Boolean {
        val ext = filename.substringAfterLast('.', "").lowercase()
        if (ext in NON_ARCHIVE_EXTS) return false
        if (ext == "zip") return true
        val mimeLow = mimeType.lowercase()
        return mimeLow == "application/zip" ||
            mimeLow == "application/x-zip-compressed" ||
            mimeLow == "application/x-zip" ||
            (mimeLow == "application/octet-stream" && (filename.contains("聊天记录") || ext.isEmpty()))
    }

    /**
     * Ultra-fast (~1-2ms) Central Directory inspection for a staged local ZIP file.
     * Never decompresses non-.txt attachments; supports UTF-8 with automatic GB18030 fallback.
     */
    fun inspectStagedZip(file: File, filename: String = file.name): WeChatZipPreview {
        if (!file.isFile || file.length() <= 0L) return WeChatZipPreview()
        return try {
            val utf8Scan = try {
                scanZipFile(file, Charsets.UTF_8)
            } catch (_: IllegalArgumentException) {
                null
            } catch (_: ZipException) {
                null
            }
            val scan = if (utf8Scan == null || utf8Scan.sawMalformedName) {
                runCatching { scanZipFile(file, GB18030) }.getOrNull() ?: utf8Scan
            } else {
                utf8Scan
            } ?: return WeChatZipPreview()

            buildPreviewFromScan(scan, filename)
        } catch (_: Exception) {
            WeChatZipPreview()
        }
    }

    fun inspectWeChatZip(context: Context, uri: Uri, filename: String = ""): WeChatZipPreview =
        inspectWeChatZip(context.contentResolver, uri, filename)

    fun inspectWeChatZip(resolver: ContentResolver, uri: Uri, filename: String = ""): WeChatZipPreview {
        return try {
            val utf8Scan = try {
                resolver.openInputStream(uri)?.use { rawIn ->
                    scanZipStream(rawIn, Charsets.UTF_8)
                }
            } catch (_: IllegalArgumentException) {
                null
            } catch (_: ZipException) {
                null
            }
            val scan = if (utf8Scan == null || utf8Scan.sawMalformedName) {
                runCatching {
                    resolver.openInputStream(uri)?.use { rawIn ->
                        scanZipStream(rawIn, GB18030)
                    }
                }.getOrNull() ?: utf8Scan
            } else {
                utf8Scan
            } ?: return WeChatZipPreview()

            buildPreviewFromScan(scan, filename)
        } catch (_: Exception) {
            WeChatZipPreview()
        }
    }

    private data class ZipScanResult(
        val valid: Boolean = false,
        val sawMalformedName: Boolean = false,
        val chatTextBytes: ByteArray? = null,
        val fallbackTxtBytes: ByteArray? = null,
        val txtCount: Int = 0,
        val attachmentCount: Int = 0,
    )

    private fun scanZipFile(file: File, charset: Charset): ZipScanResult {
        ZipFile(file, charset).use { zf ->
            var entryCount = 0
            var totalUncompressed = 0L
            var txtCount = 0
            var attachmentCount = 0
            var namedChatEntry: ZipEntry? = null
            var fallbackTxtEntry: ZipEntry? = null
            var sawMalformed = false

            val entries = zf.entries()
            while (entries.hasMoreElements()) {
                val entry = entries.nextElement()
                entryCount++
                if (entryCount > MAX_ENTRIES) return ZipScanResult(valid = false)

                val entrySize = entry.size
                if (entrySize > 0L) {
                    totalUncompressed += entrySize
                    if (totalUncompressed > MAX_TOTAL_UNCOMPRESSED_BYTES) {
                        return ZipScanResult(valid = false)
                    }
                }

                if (entry.isDirectory) continue

                val rawName = entry.name
                if (rawName.contains('\uFFFD')) sawMalformed = true
                val normName = rawName.replace('\\', '/')
                if (isNonArchiveMarker(normName)) return ZipScanResult(valid = false)
                if (isIgnoredMetadataPath(normName)) continue

                val base = normName.substringAfterLast('/')
                if (base.isBlank() || base.startsWith("._")) continue

                val baseLow = base.lowercase()
                if (baseLow.endsWith(".txt")) {
                    txtCount++
                    if (isNamedChatFile(baseLow) && namedChatEntry == null) {
                        namedChatEntry = entry
                    } else if (fallbackTxtEntry == null && txtCount == 1) {
                        fallbackTxtEntry = entry
                    }
                } else {
                    attachmentCount++
                }
            }

            if (entryCount == 0) return ZipScanResult(valid = false)

            // Only decompress the single chosen .txt entry; attachments are NEVER decompressed.
            val chatBytes = namedChatEntry?.let { entry ->
                BufferedInputStream(zf.getInputStream(entry), STREAM_BUFFER_BYTES).use {
                    readCapped(it, MAX_CHAT_TXT_BYTES)
                }
            }
            val fallbackBytes = if (chatBytes == null && fallbackTxtEntry != null) {
                BufferedInputStream(zf.getInputStream(fallbackTxtEntry), STREAM_BUFFER_BYTES).use {
                    readCapped(it, MAX_CHAT_TXT_BYTES)
                }
            } else {
                null
            }

            return ZipScanResult(
                valid = true,
                sawMalformedName = sawMalformed,
                chatTextBytes = chatBytes,
                fallbackTxtBytes = fallbackBytes,
                txtCount = txtCount,
                attachmentCount = attachmentCount,
            )
        }
    }

    private fun scanZipStream(rawIn: InputStream, charset: Charset): ZipScanResult {
        var chatTextBytes: ByteArray? = null
        var fallbackTxtBytes: ByteArray? = null
        var txtCount = 0
        var attachmentCount = 0
        var entryCount = 0
        var totalUncompressed = 0L
        var sawMalformed = false

        BufferedInputStream(rawIn, STREAM_BUFFER_BYTES).use { buffered ->
            ZipInputStream(buffered, charset).use { zis ->
                while (true) {
                    val entry = zis.nextEntry ?: break
                    entryCount++
                    if (entryCount > MAX_ENTRIES) return ZipScanResult(valid = false)

                    val entrySize = entry.size
                    if (entrySize > 0L) {
                        totalUncompressed += entrySize
                        if (totalUncompressed > MAX_TOTAL_UNCOMPRESSED_BYTES) {
                            return ZipScanResult(valid = false)
                        }
                    }

                    if (entry.isDirectory) {
                        zis.closeEntry()
                        continue
                    }

                    val rawName = entry.name
                    if (rawName.contains('\uFFFD')) sawMalformed = true
                    val normName = rawName.replace('\\', '/')
                    if (isNonArchiveMarker(normName)) {
                        zis.closeEntry()
                        return ZipScanResult(valid = false)
                    }
                    if (isIgnoredMetadataPath(normName)) {
                        zis.closeEntry()
                        continue
                    }

                    val base = normName.substringAfterLast('/')
                    if (base.isBlank() || base.startsWith("._")) {
                        zis.closeEntry()
                        continue
                    }

                    val baseLow = base.lowercase()
                    if (baseLow.endsWith(".txt")) {
                        txtCount++
                        if (isNamedChatFile(baseLow) && chatTextBytes == null) {
                            chatTextBytes = readCapped(zis, MAX_CHAT_TXT_BYTES)
                        } else if (fallbackTxtBytes == null && txtCount == 1) {
                            fallbackTxtBytes = readCapped(zis, MAX_CHAT_TXT_BYTES)
                        }
                    } else {
                        attachmentCount++
                    }
                    zis.closeEntry()
                }
            }
        }

        if (entryCount == 0) return ZipScanResult(valid = false)
        return ZipScanResult(
            valid = true,
            sawMalformedName = sawMalformed,
            chatTextBytes = chatTextBytes,
            fallbackTxtBytes = fallbackTxtBytes,
            txtCount = txtCount,
            attachmentCount = attachmentCount,
        )
    }

    private fun buildPreviewFromScan(scan: ZipScanResult, filename: String): WeChatZipPreview {
        if (!scan.valid) return WeChatZipPreview()

        val chosenBytes = scan.chatTextBytes ?: run {
            val fb = scan.fallbackTxtBytes ?: return WeChatZipPreview()
            val sample = decodeText(fb)
            val looksChat = filename.contains("聊天记录") ||
                filename.lowercase().contains("chathistory") ||
                LINK_PREFIX_REGEX.containsMatchIn(sample) ||
                PLACEHOLDER_REGEX.containsMatchIn(sample)
            if (scan.txtCount == 1 && looksChat) fb else return WeChatZipPreview()
        }

        val rawTxt = decodeText(chosenBytes)
        val lines = rawTxt.replace("\r\n", "\n").replace("\r", "\n")
            .split('\n')
            .map { it.trim() }
            .filter { it.isNotBlank() }

        if (lines.isEmpty() && scan.attachmentCount == 0) {
            return WeChatZipPreview(isChatExport = true, mode = "none")
        }

        if (scan.attachmentCount > 0) {
            // Delegate ZIPs with embedded images/docs to backend unpacker so all attachments are preserved
            return WeChatZipPreview(
                isChatExport = true,
                mode = "server_unpack",
                chatText = truncateChatText(lines.joinToString("\n")),
                attachmentCount = scan.attachmentCount,
            )
        }

        val links = mutableListOf<ExtractedShareLink>()
        val seenUrls = HashSet<String>()
        val proseLines = mutableListOf<String>()
        var skipNext = false

        for (i in lines.indices) {
            if (skipNext) {
                skipNext = false
                continue
            }
            val line = lines[i]
            val matches = URL_REGEX.findAll(line).toList()
            if (matches.isNotEmpty()) {
                val prefix = line.substring(0, matches.first().range.first).trim()
                val title = LINK_PREFIX_REGEX.replace(prefix, "").trim(' ', ':', '-', '—', '·', '•', '\t')
                for (m in matches) {
                    val url = m.value.trim().trimEnd { it in TRAILING_PUNCT }
                    if (url.isNotBlank() && seenUrls.add(url) && links.size < 10) {
                        links.add(ExtractedShareLink(title = title.take(120), url = url))
                    }
                }
                continue
            }

            if (LINK_PREFIX_REGEX.containsMatchIn(line) && i + 1 < lines.size) {
                val nextLine = lines[i + 1]
                if (URL_REGEX.matches(nextLine)) {
                    val url = nextLine.trim().trimEnd { it in TRAILING_PUNCT }
                    if (url.isNotBlank() && seenUrls.add(url) && links.size < 10) {
                        val title = LINK_PREFIX_REGEX.replace(line, "").trim(' ', ':', '-', '—', '·', '•', '\t')
                        links.add(ExtractedShareLink(title = title.take(120), url = url))
                    }
                    skipNext = true
                    continue
                }
            }

            if (PLACEHOLDER_REGEX.matches(line) ||
                TIMESTAMP_HEADER_REGEX.matches(line) ||
                SENDER_HEADER_REGEX.matches(line)
            ) {
                continue
            }
            proseLines.add(line)
        }

        val proseChars = proseLines.sumOf { it.length }
        val extraProse = truncateChatText(proseLines.joinToString("\n").trim())
        val cleanedFull = truncateChatText(lines.joinToString("\n").trim())

        return if (links.isNotEmpty() && proseChars < 240 && proseLines.size <= 3) {
            WeChatZipPreview(
                isChatExport = true,
                mode = "urls",
                links = links,
                chatText = cleanedFull,
                extraProse = extraProse,
            )
        } else if (cleanedFull.isNotBlank()) {
            WeChatZipPreview(
                isChatExport = true,
                mode = "chat_text",
                links = links,
                chatText = cleanedFull,
                extraProse = extraProse,
            )
        } else {
            WeChatZipPreview(isChatExport = true, mode = "none")
        }
    }

    private fun isNonArchiveMarker(normName: String): Boolean =
        normName == "word/document.xml" ||
            normName == "xl/workbook.xml" ||
            normName == "ppt/presentation.xml" ||
            normName == "AndroidManifest.xml"

    private fun isIgnoredMetadataPath(normName: String): Boolean =
        normName.startsWith("__MACOSX/") || normName.contains("/__MACOSX/")

    private fun isNamedChatFile(baseLow: String): Boolean =
        baseLow in CHAT_TXT_NAMES ||
            baseLow.startsWith("聊天记录") ||
            baseLow.startsWith("chathistory")

    private fun readCapped(input: InputStream, maxBytes: Int): ByteArray {
        val out = ByteArrayOutputStream(minOf(maxBytes, 64 * 1024))
        val buf = ByteArray(16 * 1024)
        var remaining = maxBytes
        while (remaining > 0) {
            val n = input.read(buf, 0, minOf(buf.size, remaining))
            if (n <= 0) break
            out.write(buf, 0, n)
            remaining -= n
        }
        return out.toByteArray()
    }

    internal fun truncateChatText(text: String, maxChars: Int = MAX_CHAT_TEXT_CHARS): String {
        if (text.length <= maxChars) return text
        val budget = (maxChars - TRUNCATION_SUFFIX.length).coerceAtLeast(1)
        var cut = budget
        // Avoid splitting a UTF-16 surrogate pair
        if (cut > 0 && cut < text.length && Character.isHighSurrogate(text[cut - 1])) {
            cut--
        }
        // Prefer breaking at a newline near the end for readability
        val nl = text.lastIndexOf('\n', startIndex = (cut - 1).coerceAtLeast(0))
        if (nl >= budget - 2000 && nl > 0) {
            cut = nl
        }
        return text.substring(0, cut).trimEnd() + TRUNCATION_SUFFIX
    }

    private fun decodeText(bytes: ByteArray): String {
        val raw = bytes.toString(Charsets.UTF_8)
        // Strip UTF-8 BOM if present; fall back to GB18030 when UTF-8 replacement chars appear
        val cleaned = if (raw.startsWith('\uFEFF')) raw.substring(1) else raw
        // If capped at MAX_CHAT_TXT_BYTES, drop up to 3 trailing bytes that could be a split multi-byte UTF-8 sequence
        val checkRegion = if (bytes.size == MAX_CHAT_TXT_BYTES && cleaned.length > 4) {
            cleaned.substring(0, cleaned.length - 3)
        } else {
            cleaned
        }
        return if (checkRegion.contains('\uFFFD')) {
            runCatching { String(bytes, GB18030) }.getOrDefault(cleaned)
        } else {
            cleaned.trimEnd('\uFFFD')
        }
    }
}
