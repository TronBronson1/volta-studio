$ErrorActionPreference = "Stop"
$StudioDir = $PSScriptRoot
$PythonExe = Join-Path $StudioDir ".venv\Scripts\python.exe"
$Port = 3000

if (-not (Test-Path $PythonExe)) {
    throw "Virtual environment not found at $PythonExe"
}

# Check if Volta Studio is already listening on port 3000
$AlreadyUp = $false
try {
    $null = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/status" -TimeoutSec 2
    $AlreadyUp = $true
} catch {
    $AlreadyUp = $false
}

if (-not $AlreadyUp) {
    Write-Host "Starting Volta Studio backend on http://0.0.0.0:$Port ..." -ForegroundColor Cyan
    Start-Process -FilePath $PythonExe `
        -ArgumentList "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "$Port" `
        -WorkingDirectory $StudioDir `
        -WindowStyle Hidden

    # Wait for /api/status
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 300
        try {
            $null = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/status" -TimeoutSec 1
            $AlreadyUp = $true
            break
        } catch {}
    }
}

if (-not $AlreadyUp) {
    throw "Volta Studio failed to start on port $Port"
}

# Open in desktop app-window mode (Edge or Chrome), fallback to default browser
$Edge = "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
$Chrome = "${env:ProgramFiles}\Google\Chrome\Application\chrome.exe"
$AppUrl = "http://localhost:$Port"

if (Test-Path $Edge) {
    Start-Process -FilePath $Edge -ArgumentList "--app=$AppUrl"
} elseif (Test-Path $Chrome) {
    Start-Process -FilePath $Chrome -ArgumentList "--app=$AppUrl"
} else {
    Start-Process $AppUrl
}

Write-Host "Volta Studio launched at $AppUrl" -ForegroundColor Green
