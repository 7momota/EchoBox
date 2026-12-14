[CmdletBinding()]
param(
    [string]$SigningDirectory = (Join-Path $PSScriptRoot 'keystore'),
    [switch]$Offline
)
$ErrorActionPreference = 'Stop'
$previousPassword = $env:ECHOBOX_KS_PASS
$previousFile = $env:ECHOBOX_KS_FILE
Push-Location -LiteralPath $PSScriptRoot
try {
    if (-not $env:ECHOBOX_KS_FILE) {
        $env:ECHOBOX_KS_FILE = Join-Path $SigningDirectory 'echobox-release.jks'
    }
    if (-not (Test-Path -LiteralPath $env:ECHOBOX_KS_FILE -PathType Leaf)) {
        throw 'No release keystore. Refusing to sign a release with a debug key.'
    }
    if (-not $env:ECHOBOX_KS_PASS) {
        $sealed = Join-Path $SigningDirectory 'echobox-signing.dpapi'
        if (-not (Test-Path -LiteralPath $sealed -PathType Leaf)) {
            throw 'Set ECHOBOX_KS_PASS in the build environment or provision a user-bound DPAPI file.'
        }
        $secret = ConvertTo-SecureString -String ([IO.File]::ReadAllText($sealed).Trim())
        $env:ECHOBOX_KS_PASS = [Net.NetworkCredential]::new('', $secret).Password
        $secret.Dispose()
    }
    $buildArgs = @('--no-daemon', '--no-configuration-cache', '--console=plain', ':app:assembleRelease')
    if ($Offline) { $buildArgs += '--offline' }
    & .\gradlew.bat @buildArgs
    if ($LASTEXITCODE -ne 0) { throw 'Android release build failed' }
    $apk = Join-Path $PSScriptRoot 'app\build\outputs\apk\release\app-release.apk'
    if (-not (Test-Path -LiteralPath $apk -PathType Leaf)) { throw 'No signed release APK' }
    Get-FileHash -LiteralPath $apk -Algorithm SHA256
} finally {
    $env:ECHOBOX_KS_PASS = $previousPassword
    $env:ECHOBOX_KS_FILE = $previousFile
    Pop-Location
}
