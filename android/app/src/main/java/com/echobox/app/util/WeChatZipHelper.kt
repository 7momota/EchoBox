package com.echobox.app.util

import android.content.ContentResolver
import android.net.Uri
import java.io.ByteArrayOutputStream
import java.nio.charset.Charset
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

    private const val MAX_ENTRIES = 100
    private const val MAX_CHAT_TXT_BYTES = 512 * 1024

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

    fun inspectWeChatZip(resolver: ContentResolver, uri: Uri, filename: String): WeChatZipPreview {
        return try {
            var chatTextBytes: ByteArray? = null
            var fallbackTxtBytes: ByteArray? = null
            var txtCount = 0
            var attachmentCount = 0
            var entryCount = 0
            var isNonArchiveContainer = false

            resolver.openInputStream(uri)?.use { rawIn ->
                ZipInputStream(rawIn).use { zis ->
                    while (entryCount < MAX_ENTRIES) {
                        val entry = zis.nextEntry ?: break
                        entryCount++
                        if (entry.isDirectory) {
                            zis.closeEntry()
                            continue
                        }
                        val normName = entry.name.replace('\\', '/')
                        if (normName == "word/document.xml" ||
                            normName == "xl/workbook.xml" ||
                            normName == "ppt/presentation.xml" ||
                            normName == "AndroidManifest.xml"
                        ) {
                            isNonArchiveContainer = true
                            zis.closeEntry()
                            break
                        }
                        if (normName.startsWith("__MACOSX/") || normName.contains("/__MACOSX/")) {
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
                            val isNamedChat = baseLow in CHAT_TXT_NAMES ||
                                baseLow.startsWith("聊天记录") ||
                                baseLow.startsWith("chathistory")
                            if (isNamedChat && chatTextBytes == null) {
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

            if (isNonArchiveContainer || entryCount == 0) {
                return WeChatZipPreview()
            }

            val chosenBytes = chatTextBytes ?: run {
                val fb = fallbackTxtBytes ?: return WeChatZipPreview()
                val sample = decodeText(fb)
                val looksChat = filename.contains("聊天记录") ||
                    filename.lowercase().contains("chathistory") ||
                    LINK_PREFIX_REGEX.containsMatchIn(sample) ||
                    PLACEHOLDER_REGEX.containsMatchIn(sample)
                if (txtCount == 1 && looksChat) fb else return WeChatZipPreview()
            }

            val rawTxt = decodeText(chosenBytes)
            val lines = rawTxt.replace("\r\n", "\n").replace("\r", "\n")
                .split('\n')
                .map { it.trim() }
                .filter { it.isNotBlank() }

            if (lines.isEmpty() && attachmentCount == 0) {
                return WeChatZipPreview(isChatExport = true, mode = "none")
            }

            if (attachmentCount > 0) {
                // Delegate ZIPs with embedded images/docs to backend unpacker so all attachments are preserved
                return WeChatZipPreview(
                    isChatExport = true,
                    mode = "server_unpack",
                    chatText = lines.joinToString("\n"),
                    attachmentCount = attachmentCount,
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
            val extraProse = proseLines.joinToString("\n").trim()
            val cleanedFull = lines.joinToString("\n").trim()

            if (links.isNotEmpty() && proseChars < 240 && proseLines.size <= 3) {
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
        } catch (_: Exception) {
            WeChatZipPreview()
        }
    }

    private fun readCapped(zis: ZipInputStream, maxBytes: Int): ByteArray? {
        val out = ByteArrayOutputStream()
        val buf = ByteArray(8192)
        var total = 0
        while (true) {
            val n = zis.read(buf)
            if (n <= 0) break
            total += n
            if (total > maxBytes) return null
            out.write(buf, 0, n)
        }
        return out.toByteArray()
    }

    private fun decodeText(bytes: ByteArray): String {
        val raw = bytes.toString(Charsets.UTF_8)
        // Strip UTF-8 BOM if present; fall back to GBK when UTF-8 replacement chars appear
        val cleaned = if (raw.startsWith('\uFEFF')) raw.substring(1) else raw
        return if (cleaned.contains('\uFFFD')) {
            runCatching { String(bytes, Charset.forName("GB18030")) }.getOrDefault(cleaned)
        } else {
            cleaned
        }
    }
}
