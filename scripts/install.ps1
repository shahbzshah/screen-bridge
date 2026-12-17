#requires -Version 5.1
<#
.SYNOPSIS
  Screen Bridge installer (idempotent).
.DESCRIPTION
  Creates runtime folders, generates tokens if missing, writes the config with
  an Admin-only ACL, registers the logon scheduled task (Interactive logon),
  maps Tailscale Serve https://<magicdns>:8443 -> http://127.0.0.1:8765,
  checks firewall state and starts the agent.
  Tokens are NEVER printed unless -ShowTokens is passed explicitly.
.PARAMETER RotateToken
  Regenerate both tokens (ziggy_token and owner_token), then restart the agent.
.PARAMETER ShowTokens
  Print both tokens to this console once (the only way to see them again).
#>
param(
    [switch]$RotateToken,
    [switch]$ShowTokens
)
$ErrorActionPreference = "Stop"

$RepoDir = Split-Path -Parent $PSScriptRoot
$AgentScript = Join-Path $RepoDir "agent\screen_bridge.py"
$RuntimeDir = Join-Path $env:LOCALAPPDATA "ScreenBridge"
$ConfigPath = Join-Path $RuntimeDir "config.json"
$LogsDir = Join-Path $RuntimeDir "logs"
$TaskName = "ScreenBridgeAgent"
$Port = 8765
$ServeHttpsPort = 8443
$HealthUrl = "http://127.0.0.1:$Port/v1/health"

function New-Token {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return (($bytes | ForEach-Object { $_.ToString("x2") }) -join "")
}

function Write-Utf8NoBom([string]$Path, [string]$Text) {
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Text, $enc)
}

function Disable-Inheritance([string]$Path) {
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer) {
        & icacls $Path /inheritance:r /grant:r "${me}:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "BUILTIN\Administrators:(OI)(CI)F" | Out-Null
    } else {
        & icacls $Path /inheritance:r /grant:r "${me}:F" "SYSTEM:F" "BUILTIN\Administrators:F" | Out-Null
    }
    if ($LASTEXITCODE -ne 0) { Write-Warning "icacls returned $LASTEXITCODE for $Path" }
}

Write-Host "== Screen Bridge install =="
Write-Host "repo:    $RepoDir"
Write-Host "runtime: $RuntimeDir"

if (-not (Test-Path $AgentScript)) { throw "agent not found: $AgentScript" }

# 1. folders
New-Item -ItemType Directory -Force -Path $RuntimeDir, $LogsDir | Out-Null
Disable-Inheritance $RuntimeDir

# 2. config + tokens
$existing = $null
if (Test-Path $ConfigPath) {
    try { $existing = Get-Content -Path $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { $existing = $null }
}
$needWrite = $false
if ($null -eq $existing -or $RotateToken -or -not $existing.ziggy_token -or -not $existing.owner_token) {
    $cfg = [ordered]@{
        ziggy_token              = New-Token
        owner_token              = New-Token
        host                     = "127.0.0.1"
        port                     = $Port
        control_minutes          = 15
        cooldown_s               = 60
        allow_local_test_control = $false
    }
    $needWrite = $true
    if ($RotateToken) { Write-Host "Rotated both tokens." } else { Write-Host "Generated tokens." }
} else {
    $cfg = [ordered]@{
        ziggy_token              = $existing.ziggy_token
        owner_token              = $existing.owner_token
        host                     = "127.0.0.1"
        port                     = if ($existing.port) { [int]$existing.port } else { $Port }
        control_minutes          = if ($null -ne $existing.control_minutes) { $existing.control_minutes } else { 15 }
        cooldown_s               = if ($null -ne $existing.cooldown_s) { $existing.cooldown_s } else { 60 }
        allow_local_test_control = if ($null -ne $existing.allow_local_test_control) { [bool]$existing.allow_local_test_control } else { $false }
    }
    Write-Host "Keeping existing config (idempotent)."
}
if ($needWrite) {
    Write-Utf8NoBom $ConfigPath (($cfg | ConvertTo-Json -Depth 4) + "`n")
    Disable-Inheritance $ConfigPath
}

# 3. scheduled task (at logon, interactive session = where the desktop lives)
$python = (Get-Command python -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path -Parent $python) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $python }
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$AgentScript`"" -WorkingDirectory $RepoDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description "Screen Bridge agent (VIEW by default) - https://<magicdns>:$ServeHttpsPort" -Force | Out-Null
Write-Host "Scheduled task '$TaskName' registered (logon trigger, interactive, $pythonw)."

# 4. Tailscale Serve: HTTPS 8443 -> 127.0.0.1:8765
$ts = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
if (-not $ts) {
    $candidate = Join-Path $env:ProgramFiles "Tailscale\tailscale.exe"
    if (Test-Path $candidate) { $ts = $candidate }
}
if (-not $ts) { throw "tailscale.exe not found on PATH" }
$serveOut = & $ts serve --bg "--https=$ServeHttpsPort" "http://127.0.0.1:$Port" 2>&1 | Out-String
if ($LASTEXITCODE -ne 0) {
    Write-Warning "tailscale serve failed ($LASTEXITCODE): $serveOut"
} else {
    Write-Host "Tailscale Serve configured: https://<magicdns>:$ServeHttpsPort -> http://127.0.0.1:$Port"
}
$status = & $ts serve status 2>&1 | Out-String
if ($status -match "$ServeHttpsPort") { Write-Host "Serve status includes :$ServeHttpsPort." } else { Write-Warning "Serve status does not mention :$ServeHttpsPort.`n$status" }

# 5. firewall check (loopback bind needs no inbound rule)
try {
    $profiles = Get-NetFirewallProfile -ErrorAction Stop
    Write-Host ("Firewall: " + (($profiles | ForEach-Object { "$($_.Name)=$($_.Enabled)" }) -join ", ") + " (no inbound rule needed: agent binds 127.0.0.1 only)")
} catch {
    Write-Host "Firewall: could not query profiles ($($_.Exception.Message))"
}

# 6. (re)start agent through the scheduled task
& (Join-Path $PSScriptRoot "stop.ps1") -Quiet | Out-Null
Start-ScheduledTask -TaskName $TaskName
$healthy = $false
$sw = [Diagnostics.Stopwatch]::StartNew()
$headers = @{ Authorization = "Bearer $($cfg.owner_token)" }
while ($sw.Elapsed.TotalSeconds -lt 15) {
    try {
        $r = Invoke-RestMethod -Uri $HealthUrl -Headers $headers -TimeoutSec 2
        if ($r.ok -and $r.mode -eq "view") { $healthy = $true; break }
    } catch { }
    Start-Sleep -Milliseconds 250
}
if ($healthy) { Write-Host ("Agent healthy after {0:N2}s (mode=view)." -f $sw.Elapsed.TotalSeconds) }
else { Write-Warning "Agent did not answer health within 15s. Check $LogsDir\agent.log" }

# 7. tokens
if ($ShowTokens) {
    Write-Host ""
    Write-Host "ziggy_token (for Ziggy/Muse connector secure storage): $($cfg.ziggy_token)"
    Write-Host "owner_token (for Megah's Android APK only):            $($cfg.owner_token)"
    Write-Host ""
} else {
    Write-Host "Tokens stored in $ConfigPath (ACL: current user/Admin only). Run 'scripts\install.ps1 -ShowTokens' in your own console to display them once."
}
Write-Host "Done."
