#requires -Version 5.1
<#
.SYNOPSIS
  Screen Bridge Portable v2 one-command build.
  1. PyInstaller: agent\screen_bridge.py -> build\agent\ScreenBridgeAgent.exe (onefile, no console)
  2. csc.exe: installer\ScreenBridgeInstaller.cs + embedded agent exe -> dist\ScreenBridgeSetup.exe
  The resulting ScreenBridgeSetup.exe runs on any Windows PC with no Python/Pillow.
  Tailscale is downloaded/guided by the installer itself if missing.
#>
$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $PSScriptRoot
$AgentPy = Join-Path $RepoDir "agent\screen_bridge.py"
$Source = Join-Path $RepoDir "installer\ScreenBridgeInstaller.cs"
$BuildDir = Join-Path $RepoDir "build"
$AgentExe = Join-Path $BuildDir "agent\ScreenBridgeAgent.exe"
$OutDir = Join-Path $RepoDir "dist"
$OutExe = Join-Path $OutDir "ScreenBridgeSetup.exe"

foreach ($f in @($Source, $AgentPy)) { if (-not (Test-Path $f)) { throw "missing $f" } }
New-Item -ItemType Directory -Force -Path $OutDir, (Join-Path $BuildDir "agent") | Out-Null

Write-Host "== Step 1: PyInstaller agent exe =="
python -m PyInstaller --version
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing PyInstaller..."
    python -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "pip install pyinstaller failed" }
}
python -m PyInstaller --onefile --noconsole --name ScreenBridgeAgent `
    --distpath (Join-Path $BuildDir "agent") `
    --workpath (Join-Path $BuildDir "pyi-work") `
    --specpath $BuildDir `
    --noconfirm --clean `
    $AgentPy
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $AgentExe)) { throw "PyInstaller failed with exit code $LASTEXITCODE" }
$agentFi = Get-Item $AgentExe
Write-Host ("Agent exe: {0} ({1:N0} bytes) SHA256 {2}" -f $agentFi.FullName, $agentFi.Length,
    (Get-FileHash $AgentExe -Algorithm SHA256).Hash)

Write-Host "== Step 2: installer exe (csc, embeds agent exe) =="
$cscCandidates = @(
    (Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"),
    (Join-Path $env:WINDIR "Microsoft.NET\Framework\v4.0.30319\csc.exe")
)
$csc = $cscCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $csc) { throw "csc.exe (.NET Framework 4.x) not found" }

if (Test-Path $OutExe) {
    $backup = Join-Path $OutDir "ScreenBridgeSetup-previous.exe"
    Copy-Item $OutExe $backup -Force
    Write-Host "Backed up previous setup exe to $backup"
}

$argsList = @(
    "/nologo",
    "/target:winexe",
    "/optimize+",
    "/platform:anycpu",
    "/out:$OutExe",
    "/resource:$AgentExe,ScreenBridgeAgent.exe",
    "/r:System.Windows.Forms.dll",
    "/r:System.Drawing.dll",
    "/r:System.Management.dll",
    $Source
)
& $csc @argsList
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $OutExe)) { throw "csc failed with exit code $LASTEXITCODE" }

$fi = Get-Item $OutExe
$hash = (Get-FileHash $OutExe -Algorithm SHA256).Hash
Write-Host ("Built {0} ({1:N0} bytes)" -f $fi.FullName, $fi.Length)
Write-Host ("SHA256 {0}" -f $hash)
Write-Host "PORTABLE BUILD OK"
