#requires -Version 5.1
<# Starts the Screen Bridge agent through the scheduled task and waits for health. #>
param([int]$TimeoutSec = 15)
$ErrorActionPreference = "Stop"
$TaskName = "ScreenBridgeAgent"
$ConfigPath = Join-Path $env:LOCALAPPDATA "ScreenBridge\config.json"
$AgentScript = Join-Path (Split-Path -Parent $PSScriptRoot) "agent\screen_bridge.py"

function Get-Token {
    if (Test-Path $ConfigPath) {
        try {
            $cfg = Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
            return $cfg.owner_token
        } catch { }
    }
    return $null
}

$token = Get-Token
function Test-Health {
    try {
        $headers = @{}
        if ($token) { $headers["Authorization"] = "Bearer $token" }
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:8765/v1/health" -Headers $headers -TimeoutSec 2
        return [bool]$r.ok
    } catch { return $false }
}

if (Test-Health) { Write-Host "Screen Bridge already running."; exit 0 }

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    Start-ScheduledTask -TaskName $TaskName
} else {
    Write-Host "Scheduled task not found; starting agent directly."
    $python = (Get-Command python -ErrorAction Stop).Source
    $pythonw = Join-Path (Split-Path -Parent $python) "pythonw.exe"
    if (-not (Test-Path $pythonw)) { $pythonw = $python }
    Start-Process -FilePath $pythonw -ArgumentList "`"$AgentScript`"" -WorkingDirectory (Split-Path -Parent $PSScriptRoot) | Out-Null
}

$sw = [Diagnostics.Stopwatch]::StartNew()
while ($sw.Elapsed.TotalSeconds -lt $TimeoutSec) {
    if (Test-Health) { Write-Host ("Screen Bridge started ({0:N2}s)." -f $sw.Elapsed.TotalSeconds); exit 0 }
    Start-Sleep -Milliseconds 200
}
Write-Error "Screen Bridge did not become healthy within $TimeoutSec s (see $env:LOCALAPPDATA\ScreenBridge\logs\agent.log)"
exit 1
