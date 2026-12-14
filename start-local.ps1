Set-Location $PSScriptRoot
$env:PYTHONPATH = Join-Path $PSScriptRoot "backend"
Write-Host "EchoBox 启动中... 浏览器打开 http://127.0.0.1:8000/" -ForegroundColor Cyan
& (Join-Path $PSScriptRoot "backend\.venv\Scripts\python.exe") -m uvicorn app.main:app --host 127.0.0.1 --port 8000
