<#
.SYNOPSIS
    Starts Kronos WebUI + Embedded 24/7 Paper Trading Fleet as a detached Windows background process.
    Continues running 24/7 even when Antigravity or this terminal is closed.
#>
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$LogDir = Join-Path $RepoRoot "logs"
$PidFile = Join-Path $LogDir "kronos_247.pid"
$StdOutLog = Join-Path $LogDir "kronos_webui_stdout.log"
$StdErrLog = Join-Path $LogDir "kronos_webui_stderr.log"

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# Prevent duplicate instances if already running
if (Test-Path $PidFile) {
    $existingPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($existingPid -and (Get-Process -Id $existingPid -ErrorAction SilentlyContinue)) {
        Write-Host "Kronos 24/7 App is already running (PID $existingPid)."
        exit 0
    }
}

$PythonExe = (Get-Command python).Source
$env:PYTHONUNBUFFERED = "1"
$env:KRONOS_INSTANCE_TAG = "PC"

$proc = Start-Process -FilePath $PythonExe `
    -ArgumentList "webui/app.py" `
    -WorkingDirectory $RepoRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput $StdOutLog `
    -RedirectStandardError $StdErrLog `
    -PassThru

Set-Content -Path $PidFile -Value $proc.Id -Encoding ASCII
Write-Host "Kronos 24/7 App + Paper Fleet started detached (PID $($proc.Id))."
Write-Host "WebUI: http://127.0.0.1:7070 | Fleet Status: http://127.0.0.1:7070/api/fleet/status"
