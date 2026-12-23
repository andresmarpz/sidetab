#Requires -Version 5.1
<#
.SYNOPSIS
Builds the Windows Sidetab engine and desktop app, then assembles dist\Sidetab-windows-x64.zip.

.DESCRIPTION
Runs scripts/build-windows.sh with bash (Git for Windows or WSL). It cross-builds both Blood
executables and packages the zip the same way.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Bash = Get-Command bash.exe -ErrorAction SilentlyContinue
if (-not $Bash) { $Bash = Get-Command bash -ErrorAction SilentlyContinue }
if (-not $Bash) {
    throw 'bash is required to run scripts/build-windows.sh (install Git for Windows or use WSL)'
}
$Script = (Join-Path $PSScriptRoot 'build-windows.sh') -replace '\\', '/'
& $Bash.Source $Script
if ($LASTEXITCODE -ne 0) {
    throw "scripts/build-windows.sh failed (exit $LASTEXITCODE)"
}
