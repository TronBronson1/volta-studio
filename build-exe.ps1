$ErrorActionPreference = "Stop"
$StudioDir = $PSScriptRoot
$PipExe = Join-Path $StudioDir ".venv\Scripts\pip.exe"
$PyInstallerExe = Join-Path $StudioDir ".venv\Scripts\pyinstaller.exe"

if (-not (Test-Path $PipExe)) {
    throw "Virtual environment not found at $StudioDir\.venv"
}

if (-not (Test-Path $PyInstallerExe)) {
    Write-Host "Installing PyInstaller into .venv..." -ForegroundColor Cyan
    & $PipExe install pyinstaller
}

Push-Location $StudioDir
try {
    Write-Host "Building VoltaStudio.exe..." -ForegroundColor Cyan
    & $PyInstallerExe `
        --onedir `
        --name VoltaStudio `
        --noconfirm `
        --add-data "static;static" `
        --add-data "skills;skills" `
        --collect-submodules uvicorn `
        --collect-submodules fastapi `
        --collect-submodules starlette `
        --hidden-import httpx `
        launcher.py

    $DistDir = Join-Path $StudioDir "dist\VoltaStudio"
    $CfgSrc = Join-Path $StudioDir "config.json"
    if (Test-Path $CfgSrc) {
        Copy-Item -Path $CfgSrc -Destination (Join-Path $DistDir "config.json") -Force
    }

    $ExePath = Join-Path $DistDir "VoltaStudio.exe"
    $ShortcutPath = Join-Path (Split-Path $StudioDir -Parent) "Volta Studio.lnk"
    $WshShell = New-Object -ComObject WScript.Shell
    $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = $ExePath
    $Shortcut.WorkingDirectory = $DistDir
    $Shortcut.Description = "Volta Studio Control Room"
    $Shortcut.Save()

    Write-Host "Build complete: $ExePath" -ForegroundColor Green
    Write-Host "Shortcut created: $ShortcutPath" -ForegroundColor Green
} finally {
    Pop-Location
}
