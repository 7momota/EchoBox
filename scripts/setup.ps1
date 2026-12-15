<#
.SYNOPSIS
    EchoBox one-click self-hosted setup script for Windows PowerShell (5.1+ and 7+).
.DESCRIPTION
    Initializes .env with cryptographically random secrets on first run (preserving existing
    .env, secrets, and data/ on subsequent runs), enforces restrictive ACLs, rejects template
    placeholder values, starts EchoBox via Docker Compose v2 (default) or local Python 3.12+,
    and verifies http://127.0.0.1:<PORT>/health.
#>
[CmdletBinding()]
param(
    [ValidateSet('docker', 'local')]
    [string]$Mode = 'docker',
    [int]$Port = 0,
    [string]$ProjectName = '',
    [string]$ContainerName = '',
    [switch]$SkipPlaywright,
    [switch]$EnvOnly,
    [switch]$DryRun,
    [string]$PythonExe = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$EnvFile = Join-Path $RootDir '.env'
$ExampleFile = Join-Path $RootDir '.env.example'
$DataDir = Join-Path $RootDir 'data'

function Write-Info([string]$Msg) { Write-Host "[EchoBox] $Msg" -ForegroundColor Cyan }
function Write-Warn([string]$Msg) { Write-Warning "[EchoBox] $Msg" }

function New-CryptoHexSecret {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    return ([System.BitConverter]::ToString($bytes) -replace '-', '').ToLowerInvariant()
}

function Read-EnvValue([string]$FilePath, [string]$Key) {
    $val = ''
    foreach ($line in [System.IO.File]::ReadAllLines($FilePath)) {
        if ($line -match ("^" + [regex]::Escape($Key) + "=(.*)$")) {
            $val = $matches[1].Trim()
        }
    }
    return $val
}

function Set-EnvValue([string]$FilePath, [string]$Key, [string]$Value) {
    $lines = [System.Collections.Generic.List[string]]::new()
    $replaced = $false
    foreach ($line in [System.IO.File]::ReadAllLines($FilePath)) {
        if (-not $replaced -and $line -match ("^" + [regex]::Escape($Key) + "=")) {
            $lines.Add("$Key=$Value")
            $replaced = $true
        } else {
            $lines.Add($line)
        }
    }
    if (-not $replaced) {
        $lines.Add("$Key=$Value")
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllLines($FilePath, $lines, $utf8NoBom)
}

function Protect-EnvFile([string]$FilePath) {
    try {
        $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
        & icacls.exe $FilePath /inheritance:r /grant:r "${user}:(R,W)" | Out-Null
    } catch {
        Write-Warn "Could not tighten NTFS ACL on .env; please restrict access manually."
    }
}

function Test-IsPlaceholder([string]$Val) {
    $blocked = @(
        '',
        'change-me-to-a-strong-random-token',
        'change-me-to-a-32-char-random-secret',
        'dev-access-token',
        'dev-app-secret-change-in-production'
    )
    return ($blocked -contains $Val.Trim())
}

function Test-PortInUse([int]$CheckPort) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect('127.0.0.1', $CheckPort, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(400, $false)) {
            $client.EndConnect($iar)
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Test-Health([int]$CheckPort) {
    try {
        $resp = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/health" -f $CheckPort) -TimeoutSec 3 -Method Get
        return ($resp -and $resp.status -eq 'ok')
    } catch {
        return $false
    }
}

$GeneratedNewEnv = $false
$NewAccessToken = ''

if (Test-Path -LiteralPath $EnvFile -PathType Leaf) {
    Write-Info "Existing .env detected; preserving current secrets and configuration."
} else {
    if (-not (Test-Path -LiteralPath $ExampleFile -PathType Leaf)) {
        throw "Missing .env.example in $RootDir"
    }
    Copy-Item -LiteralPath $ExampleFile -Destination $EnvFile
    Protect-EnvFile $EnvFile
    $NewAccessToken = New-CryptoHexSecret
    $NewAppSecret = New-CryptoHexSecret
    Set-EnvValue -FilePath $EnvFile -Key 'ACCESS_TOKEN' -Value $NewAccessToken
    Set-EnvValue -FilePath $EnvFile -Key 'APP_SECRET' -Value $NewAppSecret
    if ($Port -gt 0) {
        Set-EnvValue -FilePath $EnvFile -Key 'PORT' -Value ([string]$Port)
    }
    Protect-EnvFile $EnvFile
    $GeneratedNewEnv = $true
    Write-Info "Created .env with freshly generated random credentials and user-only ACL."
}

$CurToken = Read-EnvValue -FilePath $EnvFile -Key 'ACCESS_TOKEN'
$CurSecret = Read-EnvValue -FilePath $EnvFile -Key 'APP_SECRET'
if ((Test-IsPlaceholder $CurToken) -or (Test-IsPlaceholder $CurSecret)) {
    throw "ACCESS_TOKEN or APP_SECRET in .env still uses a template/default value. Replace both with strong random values before starting."
}

$EnvPortStr = Read-EnvValue -FilePath $EnvFile -Key 'PORT'
$EffectivePort = if ($Port -gt 0) { $Port } elseif ($EnvPortStr -match '^\d+$') { [int]$EnvPortStr } else { 8000 }
if ($EffectivePort -lt 1 -or $EffectivePort -gt 65535) {
    throw "Invalid port: $EffectivePort"
}

$DbFile = Join-Path $DataDir 'echobox.db'
if (Test-Path -LiteralPath $DbFile -PathType Leaf) {
    Write-Info "Existing database detected at $DbFile; existing data will be preserved."
} else {
    New-Item -ItemType Directory -Force -Path (Join-Path $DataDir 'media') | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $DataDir 'releases') | Out-Null
}

if ($EnvOnly) {
    Write-Info "Environment initialized and validated (.env)."
    if ($GeneratedNewEnv) {
        Write-Host ""
        Write-Host "============================================================" -ForegroundColor Green
        Write-Host " First-time admin ACCESS_TOKEN (save now; not logged):" -ForegroundColor Green
        Write-Host " $NewAccessToken" -ForegroundColor Yellow
        Write-Host "============================================================" -ForegroundColor Green
    }
    exit 0
}

Push-Location -LiteralPath $RootDir
try {
    if ($Mode -eq 'docker') {
        $dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
        if (-not $dockerCmd) {
            throw "Docker is not installed or not on PATH. Install Docker Desktop (with Compose v2) or run with -Mode local."
        }
        & docker compose version | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Docker Compose v2 ('docker compose') is required."
        }
        & docker info | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Docker daemon is not running. Start Docker Desktop and retry."
        }

        $composeArgs = @()
        if ($ProjectName) { $composeArgs += @('-p', $ProjectName) }

        $env:PORT = [string]$EffectivePort
        if ($ContainerName) { $env:ECHOBOX_CONTAINER_NAME = $ContainerName }
        if ($SkipPlaywright) { $env:INSTALL_PLAYWRIGHT = 'false' }

        $existingCid = (& docker compose @composeArgs ps -q echobox 2>$null)
        if (-not $existingCid -and (Test-PortInUse $EffectivePort)) {
            throw "127.0.0.1:$EffectivePort is already in use by another process. Free the port or pass -Port <free-port>."
        }

        & docker compose @composeArgs config -q
        if ($LASTEXITCODE -ne 0) { throw "docker-compose.yml validation failed." }

        if ($DryRun) {
            Write-Info ("Dry run passed (mode=docker, port={0}, container={1})." -f $EffectivePort, $(if ($ContainerName) { $ContainerName } else { 'echobox-backend' }))
            exit 0
        }

        Write-Info "Building and starting EchoBox via Docker Compose on 127.0.0.1:$EffectivePort ..."
        & docker compose @composeArgs up -d --build
        if ($LASTEXITCODE -ne 0) { throw "docker compose up failed." }
    } else {
        $venvPy = Join-Path $RootDir 'backend\.venv\Scripts\python.exe'
        $basePy = if ($PythonExe) { $PythonExe } elseif (Test-Path -LiteralPath $venvPy -PathType Leaf) { $venvPy } else {
            $cmd = Get-Command python -ErrorAction SilentlyContinue
            if ($cmd) { $cmd.Source } else { '' }
        }
        if (-not $basePy -or -not (Test-Path -LiteralPath $basePy -PathType Leaf)) {
            throw "Python 3.12+ is required for -Mode local. Install Python 3.12+ or pass -PythonExe <path>."
        }
        & $basePy -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)"
        if ($LASTEXITCODE -ne 0) {
            throw "Python 3.12+ is required for -Mode local."
        }

        $pidFile = Join-Path $DataDir 'echobox.pid'
        $oldProc = $null
        if (Test-Path -LiteralPath $pidFile -PathType Leaf) {
            $oldPidRaw = (Get-Content -LiteralPath $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
            if ($oldPidRaw -and $oldPidRaw.Trim() -match '^\d+$') {
                $oldPidInt = [int]$oldPidRaw.Trim()
                $oldProc = Get-Process -Id $oldPidInt -ErrorAction SilentlyContinue
                if ($oldProc) {
                    $command = (Get-CimInstance Win32_Process -Filter "ProcessId = $oldPidInt").CommandLine
                    if (-not $command -or $command.IndexOf($venvPy, [StringComparison]::OrdinalIgnoreCase) -lt 0 -or
                        $command -notmatch ' -m uvicorn app\.main:app ') {
                        throw "The recorded PID does not belong to this EchoBox."
                    }
                }
            }
        }
        if (-not $oldProc -and (Test-PortInUse $EffectivePort)) {
            throw "127.0.0.1:$EffectivePort is already in use by another process. Free the port or pass -Port <free-port>."
        }

        if ($DryRun) {
            Write-Info "Dry run passed (mode=local, port=$EffectivePort)."
            exit 0
        }

        if (-not (Test-Path -LiteralPath $venvPy -PathType Leaf)) {
            Write-Info "Creating Python virtual environment at backend\.venv ..."
            & $basePy -m venv (Join-Path $RootDir 'backend\.venv')
            if ($LASTEXITCODE -ne 0) { throw "Failed to create virtual environment." }
        }
        if ($oldProc -and -not $oldProc.HasExited) {
            Write-Info "Stopping previous local EchoBox process (PID $oldPidInt) for clean restart..."
            & taskkill.exe /T /F /PID $oldPidInt 2>&1 | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Could not stop the local EchoBox process." }
        }
        & $venvPy -m pip install uv==0.13.15
        if ($LASTEXITCODE -ne 0) { throw "Failed to install uv." }
        $prevUv = $env:UV_PROJECT_ENVIRONMENT
        try {
            $env:UV_PROJECT_ENVIRONMENT = Join-Path $RootDir 'backend\.venv'
            & $venvPy -m uv sync --project (Join-Path $RootDir 'backend') --frozen --inexact --no-install-project
            if ($LASTEXITCODE -ne 0) { throw "Failed to install locked EchoBox dependencies." }
        } finally {
            $env:UV_PROJECT_ENVIRONMENT = $prevUv
        }

        $stdoutLog = Join-Path $DataDir 'echobox-stdout.log'
        $stderrLog = Join-Path $DataDir 'echobox-stderr.log'
        $prevPythonPath = $env:PYTHONPATH
        $prevDataDir = $env:DATA_DIR
        $prevPort = $env:PORT
        $env:PYTHONPATH = (Join-Path $RootDir 'backend')
        $env:DATA_DIR = $DataDir
        $env:PORT = [string]$EffectivePort

        Write-Info "Starting EchoBox locally on 127.0.0.1:$EffectivePort ..."
        try {
            $launcher = "import subprocess, sys; p = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', sys.argv[1], '--no-access-log', '--no-proxy-headers'], cwd=sys.argv[2], stdin=subprocess.DEVNULL, stdout=open(sys.argv[3], 'ab'), stderr=open(sys.argv[4], 'ab'), close_fds=True, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP); print(p.pid)"
            $spawnedPid = (& $venvPy -c $launcher ([string]$EffectivePort) $RootDir $stdoutLog $stderrLog).Trim()
            if ($LASTEXITCODE -ne 0 -or $spawnedPid -notmatch '^\d+$') {
                throw "Failed to launch local EchoBox process."
            }
            [System.IO.File]::WriteAllText($pidFile, $spawnedPid)
        } finally {
            $env:PYTHONPATH = $prevPythonPath
            $env:DATA_DIR = $prevDataDir
            $env:PORT = $prevPort
        }
    }

    Write-Info "Waiting for http://127.0.0.1:$EffectivePort/health ..."
    $healthy = $false
    for ($i = 0; $i -lt 90; $i++) {
        if (Test-Health $EffectivePort) {
            $healthy = $true
            break
        }
        Start-Sleep -Seconds 1
    }
    if (-not $healthy) {
        Write-Warn "Health check timed out on http://127.0.0.1:$EffectivePort/health."
        if ($Mode -eq 'docker') {
            Write-Warn "Inspect logs: docker compose logs --tail=60 echobox"
        } else {
            Write-Warn "Inspect logs: Get-Content -Tail 60 '$DataDir\echobox-stderr.log'"
        }
        exit 1
    }

    Write-Info "EchoBox is healthy and ready!"
    Write-Host ""
    Write-Host "------------------------------------------------------------" -ForegroundColor Green
    Write-Host " Web Console (local):  http://127.0.0.1:$EffectivePort/"
    Write-Host " Health Check:         http://127.0.0.1:$EffectivePort/health"
    Write-Host " Data Directory:       $DataDir"
    if ($GeneratedNewEnv) {
        Write-Host ""
        Write-Host " First-time ACCESS_TOKEN (copy now; stored only in .env):" -ForegroundColor Yellow
        Write-Host "   $NewAccessToken" -ForegroundColor Yellow
    } else {
        Write-Host ""
        Write-Host " Existing .env credentials were preserved (not printed)."
    }
    Write-Host ""
    Write-Host " Android tip: 127.0.0.1 on a phone points to the phone itself."
    Write-Host " Configure a trusted HTTPS reverse proxy (Caddy/Nginx) before"
    Write-Host " connecting the Android app. See docs/DEPLOYMENT.md."
    Write-Host "------------------------------------------------------------" -ForegroundColor Green
} finally {
    Pop-Location
}
