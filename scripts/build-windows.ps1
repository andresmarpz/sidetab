#Requires -Version 5.1
<#
.SYNOPSIS
Builds the Windows Sidetab engine and desktop app, then assembles dist\Sidetab-windows-x64.zip.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$Dist = Join-Path $Root 'dist'
$Stage = Join-Path $Dist 'Sidetab-windows-x64'
$ZipPath = Join-Path $Dist 'Sidetab-windows-x64.zip'

Write-Host '==> Building sidetab-engine (windows/)'
Push-Location (Join-Path $Root 'windows')
try {
    & cargo build --release
    if ($LASTEXITCODE -ne 0) {
        throw "cargo build failed in windows/ (exit $LASTEXITCODE)"
    }
} finally {
    Pop-Location
}
$EngineExe = Join-Path $Root 'windows\target\release\sidetab-engine.exe'
if (-not (Test-Path $EngineExe)) {
    throw "Expected $EngineExe after build"
}

Write-Host '==> Building sidetab desktop app (app/)'
Push-Location (Join-Path $Root 'app')
try {
    & cargo build --release
    if ($LASTEXITCODE -ne 0) {
        throw "cargo build failed in app/ (exit $LASTEXITCODE)"
    }
} finally {
    Pop-Location
}
$AppExe = Join-Path $Root 'app\target\release\sidetab.exe'
if (-not (Test-Path $AppExe)) {
    throw "Expected $AppExe after build"
}

Write-Host '==> Staging dist\Sidetab-windows-x64.zip'
if (Test-Path $Stage) {
    Remove-Item -Recurse -Force $Stage
}
if (Test-Path $ZipPath) {
    Remove-Item -Force $ZipPath
}
New-Item -ItemType Directory -Force -Path $Stage | Out-Null

Copy-Item $AppExe (Join-Path $Stage 'sidetab.exe')
Copy-Item $EngineExe (Join-Path $Stage 'sidetab-engine.exe')
$FontsDir = Join-Path $Stage 'fonts'
New-Item -ItemType Directory -Force -Path $FontsDir | Out-Null
Copy-Item (Join-Path $Root 'app\fonts\Inter-Regular.ttf') $FontsDir
Copy-Item (Join-Path $Root 'app\fonts\Inter-Medium.ttf') $FontsDir
Copy-Item (Join-Path $Root 'app\fonts\Inter-SemiBold.ttf') $FontsDir
Copy-Item (Join-Path $Root 'app\fonts\Inter-LICENSE.txt') $FontsDir
Copy-Item (Join-Path $PSScriptRoot 'install-windows.ps1') (Join-Path $Stage 'install-windows.ps1')
Copy-Item (Join-Path $PSScriptRoot 'uninstall-windows.ps1') (Join-Path $Stage 'uninstall-windows.ps1')

$ApkPath = Join-Path $Dist 'sidetab.apk'
if (Test-Path $ApkPath) {
    Copy-Item $ApkPath (Join-Path $Stage 'sidetab.apk')
    Write-Host '    bundled sidetab.apk'
} else {
    Write-Warning 'dist\sidetab.apk not found; run scripts/build-android.sh first to bundle the tablet app'
}

$Readme = @"
Sidetab for Windows (x64)
=========================

Contents
--------
- sidetab.exe         Desktop app (system tray / controls)
- sidetab-engine.exe  Host streaming engine (spawned by sidetab.exe)
- sidetab.apk         Android tablet app (install via adb install sidetab.apk)
- install-windows.ps1 Installs Sidetab for this user (Start menu, Settings > Apps)

0. Install (no administrator rights)
------------------------------------
  powershell -ExecutionPolicy Bypass -File install-windows.ps1 -Launch

Then open Sidetab from Start like any app. Run it again to update.

1. Install the Virtual Display Driver (one-time)
------------------------------------------------
Sidetab uses the open-source, signed Virtual Display Driver (MIT):

  https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/latest

Download and run the VirtualDriverControl portable .exe (recommended) and click
"Download & install" on the Dashboard, or install via WinGet:

  winget install VirtualDrivers.Virtual-Display-Driver

Sidetab never installs drivers silently.

2. Allow Sidetab through Windows Firewall (Wi-Fi)
-------------------------------------------------
On first run, allow sidetab-engine.exe on Private networks (TCP port 7878) when
prompted by Windows Defender Firewall. Public networks should remain unchecked.

3. Connect your tablet
----------------------
- USB: enable USB debugging on the tablet and plug it in. sidetab.exe runs
  `adb reverse tcp:7878 tcp:7878` automatically and pairs over the cable.
- Wi-Fi: ensure PC and tablet are on the same local network. Select this PC
  on the tablet and confirm the 6-digit pairing code shown on both screens.

Settings and identity keys are stored in %APPDATA%\Sidetab.
"@
Set-Content -Path (Join-Path $Stage 'README.txt') -Value $Readme -Encoding UTF8

Compress-Archive -Path (Join-Path $Stage '*') -DestinationPath $ZipPath -Force
Remove-Item -Recurse -Force $Stage

Write-Host "==> Built $ZipPath"
