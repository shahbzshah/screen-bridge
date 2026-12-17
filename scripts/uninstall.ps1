#requires -Version 5.1
<#
.SYNOPSIS
  Removes the Screen Bridge scheduled task and Tailscale Serve mapping.
  Asks before deleting config/logs unless -Yes is passed.
#>
param([switch]$Yes)
$ErrorActionPreference = "Continue"
$TaskName = "ScreenBridgeAgent"
$RuntimeDir = Join-Path $env:LOCALAPPDATA "ScreenBridge"
$ServeHttpsPort = 8443

Write-Host "== Screen Bridge uninstall =="

# 1. stop + remove scheduled task
& (Join-Path $PSScriptRoot "stop.ps1") -Quiet | Out-Null
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed scheduled task '$TaskName'."
} else {
    Write-Host "Scheduled task '$TaskName' not present."
}

# 2. remove Tailscale Serve mapping on :8443
$ts = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
if (-not $ts) {
    $candidate = Join-Path $env:ProgramFiles "Tailscale\tailscale.exe"
    if (Test-Path $candidate) { $ts = $candidate }
}
if ($ts) {
    & $ts serve clear "https:$ServeHttpsPort" 2>&1 | Out-String | Write-Host
    $status = & $ts serve status 2>&1 | Out-String
    if ($status -match "$ServeHttpsPort") {
        Write-Warning "Serve mapping still mentions :$ServeHttpsPort; trying 'tailscale serve reset'."
        & $ts serve reset 2>&1 | Out-String | Write-Host
    } else {
        Write-Host "Tailscale Serve mapping on :$ServeHttpsPort removed."
    }
} else {
    Write-Warning "tailscale.exe not found; remove the serve mapping manually."
}

# 3. config + logs (ask first unless -Yes)
if (Test-Path $RuntimeDir) {
    $answer = "n"
    if ($Yes) { $answer = "y" } else {
        $answer = Read-Host "Delete $RuntimeDir (config, tokens, logs)? [y/N]"
    }
    if ($answer -match "^[Yy]") {
        Remove-Item -Recurse -Force -Path $RuntimeDir
        Write-Host "Deleted $RuntimeDir."
    } else {
        Write-Host "Kept $RuntimeDir (tokens/logs preserved)."
    }
} else {
    Write-Host "Runtime folder not present."
}
Write-Host "Uninstall complete."
