#Requires -Version 5.1
<#
.SYNOPSIS
Removes a per-user Sidetab install (scripts/install-windows.ps1): the app, its Start menu shortcut
and its Settings > Apps entry. Installed as uninstall.ps1 in the install folder.

.DESCRIPTION
Leaves %APPDATA%\Sidetab (settings, host identity, paired tablets) unless -RemoveData, and never
touches the Virtual Display Driver or firewall rules.
#>
[CmdletBinding()]
param(
    [switch]$RemoveData,
    [switch]$Quiet
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$InstallDir = Join-Path $env:LOCALAPPDATA 'Programs\Sidetab'
$Shortcut = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Sidetab.lnk'
$UninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Sidetab'

$apps = @(Get-Process -Name 'sidetab' -ErrorAction SilentlyContinue)
foreach ($p in $apps) { [void]$p.CloseMainWindow() }
foreach ($p in $apps) {
    if (-not $p.WaitForExit(5000)) {
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        [void]$p.WaitForExit(3000)
    }
}
$prefix = (Join-Path $InstallDir '').ToLowerInvariant()
Start-Sleep -Milliseconds 500
Get-Process -Name 'sidetab-engine' -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.ToLowerInvariant().StartsWith($prefix) } |
    ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue; [void]$_.WaitForExit(3000) }

$Engine = Join-Path $InstallDir 'sidetab-engine.exe'
if (Test-Path $Engine) {
    try { & $Engine --remove-gpu-profile | Out-Null } catch { }
}

if (Test-Path $Shortcut) { Remove-Item -Force $Shortcut }
if (Test-Path $UninstallKey) { Remove-Item -Recurse -Force $UninstallKey }
if (Test-Path $InstallDir) { Remove-Item -Recurse -Force $InstallDir }
if ($RemoveData) {
    $data = Join-Path $env:APPDATA 'Sidetab'
    if (Test-Path $data) { Remove-Item -Recurse -Force $data }
}

$message = 'Sidetab was removed.'
if (-not $RemoveData) { $message += " Settings and paired tablets remain in $env:APPDATA\Sidetab." }
Write-Host $message
if (-not $Quiet -and [Environment]::UserInteractive) {
    Start-Sleep -Seconds 3
}
