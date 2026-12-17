#requires -Version 5.1
<# Stops the Screen Bridge agent (scheduled task instance + agent process). #>
param([switch]$Quiet)
$ErrorActionPreference = "SilentlyContinue"
$TaskName = "ScreenBridgeAgent"

$task = Get-ScheduledTask -TaskName $TaskName
if ($task) { Stop-ScheduledTask -TaskName $TaskName }

$procs = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -and $_.CommandLine -match "screen_bridge\.py" }
foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force
}
# wait for the listener to go away
for ($i = 0; $i -lt 30; $i++) {
    $listening = Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue
    if (-not $listening) { break }
    Start-Sleep -Milliseconds 150
}
if (-not $Quiet) { Write-Host "Screen Bridge stopped." }
exit 0
