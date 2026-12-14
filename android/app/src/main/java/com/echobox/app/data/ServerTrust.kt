package com.echobox.app.data

import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import java.security.MessageDigest

/** Keep private requests on the HTTPS origin selected by the user. No trust-all SSL fallback. */
object ServerTrust {
    const val DEFAULT = "https://example.invalid:8000"
    private const val PRIOR = "http://example.invalid:8000"

    fun normalize(input: String): String {
        val raw = input.trim().trimEnd('/')
        if (raw.isEmpty() || raw.equals(PRIOR, true)) return DEFAULT
        val address = if ("://" !in raw) "https://$raw" else raw
        // Keep unrecognized legacy servers for editing. Only the known server is auto-migrated.
        val parsed = parse(address) ?: return address
        return parsed.toString().trimEnd('/')
    }

    private fun parse(value: String): HttpUrl? {
        if ('\\' in value || value.any { it <= ' ' }) return null
        val u = value.toHttpUrlOrNull() ?: return null
        return u.takeIf { it.isHttps && it.username.isEmpty() && it.password.isEmpty() &&
            it.query == null && it.fragment == null }
    }

    fun valid(base: String): Boolean = base.isNotBlank() && parse(base) != null

    fun isPlaceholder(base: String): Boolean =
        parse(base)?.host?.equals("example.invalid", ignoreCase = true) == true

    fun sameOrigin(base: String, target: String): Boolean {
        val a = parse(base) ?: return false
        val b = target.toHttpUrlOrNull() ?: return false
        return b.isHttps && b.host == a.host && b.port == a.port &&
            b.username.isEmpty() && b.password.isEmpty() && '\\' !in target
    }

    fun isHome(base: String, target: String): Boolean {
        if (!sameOrigin(base, target)) return false
        val current = target.toHttpUrlOrNull() ?: return false
        return parse(base)?.encodedPath?.trimEnd('/') == current.encodedPath.trimEnd('/')
    }

    fun apiUrl(base: String, path: String): HttpUrl {
        val server = requireNotNull(parse(base)) { "请先配置可信的 HTTPS 服务器" }
        val raw = if (path.startsWith("/") && !path.startsWith("//")) base.trimEnd('/') + path else path
        val target = requireNotNull(raw.toHttpUrlOrNull()) { "下载地址无效" }
        require(sameOrigin(base, raw) && target.fragment == null &&
            target.encodedPath.startsWith(server.encodedPath.trimEnd('/') + "/api/v1/")) {
            "只能访问当前服务器的 API"
        }
        return target
    }

    fun apkUrl(base: String, path: String): HttpUrl {
        val uri = apiUrl(base, path)
        val folder = parse(base)!!.encodedPath.trimEnd('/') + "/api/v1/app/apk/"
        require(uri.query == null && uri.encodedPath.startsWith(folder))
        val name = uri.encodedPath.removePrefix(folder)
        require(name == "latest" || Regex("[A-Za-z0-9._-]{1,120}\\.apk", RegexOption.IGNORE_CASE).matches(name))
        return uri
    }

    fun validUpdate(current: Int, offered: Int, bytes: Long, sha256: String): Boolean =
        offered > current && bytes in 1025..(120L * 1024 * 1024) && sha256.matches(Regex("[A-Fa-f0-9]{64}"))

    fun digestHex(bytes: ByteArray): String = bytes.joinToString("") { "%02x".format(it.toInt() and 255) }

    fun keyForProfile(profile: ServerProfile): String {
        val material = profile.id + "\u0000" + profile.baseUrl + "\u0000" + profile.accessToken
        return digestHex(MessageDigest.getInstance("SHA-256").digest(material.toByteArray(Charsets.UTF_8)))
    }
}
