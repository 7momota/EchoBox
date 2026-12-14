package com.echobox.app.data

import android.content.Context
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.os.Build
import com.echobox.app.BuildConfig
import java.io.File
import java.security.MessageDigest

object UpdateVerifier {
    /** Match the exact installed signing identity, package and advertised new version before install. */
    @Suppress("DEPRECATION")
    fun verify(context: Context, file: File, release: OtaReleaseInfo): Boolean = runCatching {
        val pm = context.packageManager
        val flags = if (Build.VERSION.SDK_INT >= 28) PackageManager.GET_SIGNING_CERTIFICATES
                    else PackageManager.GET_SIGNATURES
        val candidate = pm.getPackageArchiveInfo(file.path, flags) ?: return false
        val installed = pm.getPackageInfo(context.packageName, flags)
        val version = if (Build.VERSION.SDK_INT >= 28) candidate.longVersionCode else candidate.versionCode.toLong()
        if (candidate.packageName != context.packageName || version != release.versionCode.toLong() ||
            version <= BuildConfig.VERSION_CODE || candidate.versionName != release.versionName) return false
        fun signers(pkg: PackageInfo): Set<String> {
            val signatures = if (Build.VERSION.SDK_INT >= 28) pkg.signingInfo?.apkContentsSigners else pkg.signatures
            return signatures.orEmpty().map {
                ServerTrust.digestHex(MessageDigest.getInstance("SHA-256").digest(it.toByteArray()))
            }.toSet()
        }
        val trusted = signers(installed)
        trusted.isNotEmpty() && signers(candidate) == trusted
    }.getOrDefault(false)
}
