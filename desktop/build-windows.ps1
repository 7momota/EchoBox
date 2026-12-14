<#
.SYNOPSIS
    Build EchoBox Desktop (Windows x64 portable package) with Rust + Tauri v2.
.DESCRIPTION
    Automatically prepends WinLibs MinGW64 (when using the GNU toolchain) to PATH,
    compiles the release binary, bundles WebView2Loader.dll beside EchoBox.exe,
    and produces a clean portable ZIP plus SHA-256 checksum in the requested output directory.
#>
[CmdletBinding()]
param(
    [string]$Version = '4.4.0',
    [string]$OutputDir = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if (-not $OutputDir) {
    $OutputDir = Join-Path (Resolve-Path (Join-Path $PSScriptRoot '..')).Path 'dist-desktop'
}
$TauriDir = Join-Path $PSScriptRoot 'src-tauri'

# Ensure Cargo & optional WinLibs MinGW64 (for stable-x86_64-pc-windows-gnu) are on PATH
$cargoBin = Join-Path $env:USERPROFILE '.cargo\bin'
if ((Test-Path $cargoBin) -and ($env:PATH -notlike "*$cargoBin*")) {
    $env:PATH = "$cargoBin;$env:PATH"
}
$wingetPkgs = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'
if (Test-Path $wingetPkgs) {
    $winlibs = Get-ChildItem -LiteralPath $wingetPkgs -Directory -Filter 'BrechtSanders.WinLibs.POSIX.MSVCRT*' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($winlibs) {
        $mingwBin = Join-Path $winlibs.FullName 'mingw64\bin'
        if ((Test-Path (Join-Path $mingwBin 'gcc.exe')) -and ($env:PATH -notlike "*$mingwBin*")) {
            $env:PATH = "$mingwBin;$env:PATH"
        }
    }
}

Push-Location -LiteralPath $TauriDir
try {
    Write-Host "[EchoBox Desktop] Building release binary..." -ForegroundColor Cyan
    & cargo build --release
    if ($LASTEXITCODE -ne 0) { throw "cargo build --release failed" }

    $exe = Join-Path $TauriDir 'target\release\echobox-desktop.exe'
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
        throw "Compiled binary not found at $exe"
    }

    $dll = Get-ChildItem -LiteralPath (Join-Path $TauriDir 'target\release\build') -Recurse -File -Filter 'WebView2Loader.dll' -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -match '\\x64\\' } |
        Select-Object -First 1

    $pkgName = "EchoBox-Desktop-v$Version-windows-x64"
    $stageDir = Join-Path $OutputDir $pkgName
    if (Test-Path -LiteralPath $stageDir) {
        Remove-Item -LiteralPath $stageDir -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $stageDir | Out-Null

    Copy-Item -LiteralPath $exe -Destination (Join-Path $stageDir 'EchoBox.exe')
    if ($dll) {
        Copy-Item -LiteralPath $dll.FullName -Destination (Join-Path $stageDir 'WebView2Loader.dll')
    }

    $readmeTxt = @"
EchoBox Desktop v$Version (Windows x64 便携版)
================================================

快速使用（免安装，解压双击即用）：
1. 双击 EchoBox.exe 打开设置向导。
2. 填入与 Android 手机端完全相同的 EchoBox 服务器 HTTPS 地址和 ACCESS_TOKEN。
   （若仅连接本机运行的服务，点击右上角「填入本机 127.0.0.1:8000」即可。）
3. 点击「保存并进入 EchoBox」即可在电脑大屏实时同步手机端的全部收藏、研读、长期问题与待办。

常用效率快捷键：
- Ctrl+Shift+E（冲突时自动回退 Alt+Shift+E）：随时弹出悬浮速记窗，一键收藏剪贴板内容并同步手机。
- 关闭窗口自动最小化到右下角系统托盘，右键托盘可切换服务器、开启开机自启或退出。

开源仓库：https://github.com/7momota/EchoBox
"@
    $utf8Bom = New-Object System.Text.UTF8Encoding($true)
    [System.IO.File]::WriteAllText((Join-Path $stageDir '使用说明.txt'), $readmeTxt, $utf8Bom)

    $zipPath = Join-Path $OutputDir "$pkgName.zip"
    if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
    Compress-Archive -Path (Join-Path $stageDir '*') -DestinationPath $zipPath -CompressionLevel Optimal

    $hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $shaPath = "$zipPath.sha256"
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($shaPath, "$hash  $pkgName.zip`n", $utf8NoBom)

    Write-Host "[EchoBox Desktop] Portable folder: $stageDir" -ForegroundColor Green
    Write-Host "[EchoBox Desktop] Portable ZIP:    $zipPath" -ForegroundColor Green
    Write-Host "[EchoBox Desktop] SHA-256:         $hash" -ForegroundColor Yellow
} finally {
    Pop-Location
}
