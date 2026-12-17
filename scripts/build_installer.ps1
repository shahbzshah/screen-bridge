#requires -Version 5.1
<#
.SYNOPSIS
  Builds dist\ScreenBridgeSetup.exe (Windows installer) with the .NET Framework csc.exe.
  No external toolchain needed: embeds agent\screen_bridge.py as a resource.
#>
$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $PSScriptRoot
$Source = Join-Path $RepoDir "installer\ScreenBridgeInstaller.cs"
$Agent = Join-Path $RepoDir "agent\screen_bridge.py"
$OutDir = Join-Path $RepoDir "dist"
$OutExe = Join-Path $OutDir "ScreenBridgeSetup.exe"

$cscCandidates = @(
    (Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"),
    (Join-Path $env:WINDIR "Microsoft.NET\Framework\v4.0.30319\csc.exe")
)
$csc = $cscCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $csc) { throw "csc.exe (.NET Framework 4.x) not found" }
foreach ($f in @($Source, $Agent)) { if (-not (Test-Path $f)) { throw "missing $f" } }
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$argsList = @(
    "/nologo",
    "/target:winexe",
    "/optimize+",
    "/platform:anycpu",
    "/out:$OutExe",
    "/resource:$Agent,screen_bridge.py",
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
