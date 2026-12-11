<#
.SYNOPSIS
    Cleanly stops the detached Kronos 24/7 App and its managed paper-fleet child bots.
#>
$ErrorActionPreference = "SilentlyContinue"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$PidFile = Join-Path $RepoRoot "logs\kronos_247.pid"

if (Test-Path $PidFile) {
    $rootPid = (Get-Content $PidFile | Select-Object -First 1)
    if ($rootPid) {
        # Stop child processes spawned by PaperFleetManager first
        Get-CimInstance Win32_Process | Where-Object { $_.ParentProcessId -eq [int]$rootPid } | ForEach-Object {
            Stop-Process -Id $_.ProcessId -Force
        }
        Stop-Process -Id ([int]$rootPid) -Force
        Write-Host "Stopped Kronos 24/7 App (PID $rootPid) and managed fleet bots."
    }
    Remove-Item $PidFile -Force
} else {
    Write-Host "No kronos_247.pid found."
}
