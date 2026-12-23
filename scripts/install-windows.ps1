#Requires -Version 5.1
<#
.SYNOPSIS
Installs Sidetab for the current user: %LOCALAPPDATA%\Programs\Sidetab, a Start menu shortcut and
an entry in Settings > Apps. No administrator rights; safe to run again to update.

.DESCRIPTION
1. Stops a running Sidetab (the app, and the engine it started from the install folder).
2. Copies sidetab.exe, sidetab-engine.exe, the Visual C++ runtime DLLs and sidetab.apk (if present)
   to the install folder.
3. Creates "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Sidetab.lnk".
4. Registers an uninstall entry under HKCU (unless -NoUninstallEntry), backed by uninstall.ps1.
5. Makes sure adb.exe exists for USB tablets (unless -NoAdb): if the app would not find one, downloads
   Google's platform-tools into %LOCALAPPDATA%\Android\Sdk\platform-tools and adds it to the user PATH.

It doesn't touch the Virtual Display Driver, firewall rules or anything else machine-wide.
Settings, the host identity and paired tablets stay in %APPDATA%\Sidetab.

.PARAMETER From
Folder holding sidetab.exe and sidetab-engine.exe (an unzipped Sidetab-windows-x64.zip).
Default: this script's own folder if it holds them, else the repository's build output
(dist\build-windows, dist\sidetab.apk).

.PARAMETER Build
Run scripts\build-windows.ps1 (or scripts/build-windows.sh) first (repository checkout only).

.PARAMETER NoAdb
Skip the adb check and download.

.PARAMETER Launch
Start Sidetab from the new shortcut when done.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Build -Launch
#>
[CmdletBinding()]
param(
    [string]$From,
    [switch]$Build,
    [switch]$Launch,
    [switch]$NoUninstallEntry,
    [switch]$NoAdb
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$InstallDir = Join-Path $env:LOCALAPPDATA 'Programs\Sidetab'
$Shortcut = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Sidetab.lnk'
$UninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Sidetab'
$Root = Split-Path -Parent $PSScriptRoot

# --- where the files come from ---------------------------------------------------------------
if ($Build) {
    & (Join-Path $PSScriptRoot 'build-windows.ps1')
}
if ($From) {
    $App = Join-Path $From 'sidetab.exe'
    $Engine = Join-Path $From 'sidetab-engine.exe'
    $Apk = Join-Path $From 'sidetab.apk'
    $UninstallSrc = Join-Path $From 'uninstall-windows.ps1'
} elseif (Test-Path (Join-Path $PSScriptRoot 'sidetab.exe')) {
    $App = Join-Path $PSScriptRoot 'sidetab.exe'
    $Engine = Join-Path $PSScriptRoot 'sidetab-engine.exe'
    $Apk = Join-Path $PSScriptRoot 'sidetab.apk'
    $UninstallSrc = Join-Path $PSScriptRoot 'uninstall-windows.ps1'
} else {
    $BuildDir = Join-Path $Root 'dist\build-windows'
    $App = Join-Path $BuildDir 'sidetab.exe'
    $Engine = Join-Path $BuildDir 'sidetab-engine.exe'
    $Apk = Join-Path $Root 'dist\sidetab.apk'
    $UninstallSrc = Join-Path $PSScriptRoot 'uninstall-windows.ps1'
}
foreach ($required in @($App, $Engine, $UninstallSrc)) {
    if (-not (Test-Path $required)) {
        throw "Missing $required. Build first: powershell -ExecutionPolicy Bypass -File scripts\build-windows.ps1 (or pass -Build)"
    }
}

# --- 1. stop a running Sidetab ---------------------------------------------------------------
function Stop-Sidetab {
    param([string]$Dir)
    $apps = @(Get-Process -Name 'sidetab' -ErrorAction SilentlyContinue)
    foreach ($p in $apps) {
        Write-Host "==> Closing Sidetab (pid $($p.Id))"
        # A window close quits the app, which shuts its engine down cleanly.
        [void]$p.CloseMainWindow()
    }
    foreach ($p in $apps) {
        if (-not $p.WaitForExit(5000)) {
            Write-Host "    still running; stopping pid $($p.Id)"
            Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
            [void]$p.WaitForExit(3000)
        }
    }
    # The engine exits when the app goes; stop one left running from the install folder.
    $prefix = (Join-Path $Dir '').ToLowerInvariant()
    $deadline = (Get-Date).AddSeconds(3)
    do {
        $engines = @(Get-Process -Name 'sidetab-engine' -ErrorAction SilentlyContinue |
            Where-Object { $_.Path -and $_.Path.ToLowerInvariant().StartsWith($prefix) })
        if ($engines.Count -eq 0) { return }
        Start-Sleep -Milliseconds 200
    } while ((Get-Date) -lt $deadline)
    foreach ($p in $engines) {
        Write-Host "    stopping engine pid $($p.Id)"
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        [void]$p.WaitForExit(3000)
    }
}
Stop-Sidetab -Dir $InstallDir

# --- 2. copy the files -----------------------------------------------------------------------
Write-Host "==> Installing to $InstallDir"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
function Copy-WithRetry {
    param([string]$Source, [string]$Destination)
    for ($i = 1; $i -le 10; $i++) {
        try {
            Copy-Item -LiteralPath $Source -Destination $Destination -Force
            return
        } catch {
            if ($i -eq 10) { throw }
            Start-Sleep -Milliseconds 300
        }
    }
}
Copy-WithRetry $App (Join-Path $InstallDir 'sidetab.exe')
Copy-WithRetry $Engine (Join-Path $InstallDir 'sidetab-engine.exe')
Copy-WithRetry $UninstallSrc (Join-Path $InstallDir 'uninstall.ps1')
$SourceDir = Split-Path -Parent $App
foreach ($dll in @('vcruntime140.dll', 'vcruntime140_1.dll', 'msvcp140.dll')) {
    $dllSrc = Join-Path $SourceDir $dll
    if (Test-Path -LiteralPath $dllSrc) {
        Copy-WithRetry $dllSrc (Join-Path $InstallDir $dll)
    } else {
        Write-Warning "Missing $dll next to sidetab.exe; Sidetab may not start without the Visual C++ runtime"
    }
}
$InstalledApk = Join-Path $InstallDir 'sidetab.apk'
if (Test-Path $Apk) {
    Copy-WithRetry $Apk $InstalledApk
    Write-Host '    bundled sidetab.apk'
} elseif (Test-Path $InstalledApk) {
    Write-Warning "No sidetab.apk next to the build; keeping the installed one"
} else {
    Write-Warning 'No sidetab.apk found; the app installs nothing on a USB tablet until one is bundled (scripts/build-android.sh)'
}
$InstalledApp = Join-Path $InstallDir 'sidetab.exe'

# --- 3. Start menu shortcut ------------------------------------------------------------------
Write-Host "==> Start menu shortcut: $Shortcut"
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Shortcut) | Out-Null
$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut($Shortcut)
$lnk.TargetPath = $InstalledApp
$lnk.WorkingDirectory = $InstallDir
$lnk.IconLocation = "$InstalledApp,0"
$lnk.Description = 'Use an Android tablet as a second display'
$lnk.Save()
[void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($shell)

# --- 4. uninstall entry (Settings > Apps) ----------------------------------------------------
if (-not $NoUninstallEntry) {
    $version = (Get-Item $InstalledApp).VersionInfo.ProductVersion
    if (-not $version) { $version = '0.2.0' }
    $sizeKb = [int]((Get-ChildItem $InstallDir -File | Measure-Object -Sum Length).Sum / 1KB)
    $uninstallCmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$InstallDir\uninstall.ps1`""
    New-Item -Path $UninstallKey -Force | Out-Null
    $values = @{
        DisplayName          = 'Sidetab'
        DisplayVersion       = $version
        Publisher            = 'Sidetab'
        DisplayIcon          = "$InstalledApp,0"
        InstallLocation      = $InstallDir
        UninstallString      = $uninstallCmd
        QuietUninstallString = "$uninstallCmd -Quiet"
    }
    foreach ($name in $values.Keys) {
        New-ItemProperty -Path $UninstallKey -Name $name -Value $values[$name] -PropertyType String -Force | Out-Null
    }
    foreach ($name in @('NoModify', 'NoRepair')) {
        New-ItemProperty -Path $UninstallKey -Name $name -Value 1 -PropertyType DWord -Force | Out-Null
    }
    New-ItemProperty -Path $UninstallKey -Name 'EstimatedSize' -Value $sizeKb -PropertyType DWord -Force | Out-Null
    Write-Host '==> Registered in Settings > Apps > Installed apps'
}

# --- 5. adb for USB tablets ------------------------------------------------------------------
# The app looks for adb.exe on PATH, in %ANDROID_HOME% / %ANDROID_SDK_ROOT%, then in
# %LOCALAPPDATA%\Android\Sdk (app/adb.blood). Fetch Google's platform-tools there if none exists.
function Find-Adb {
    $dirs = @($env:PATH -split ';' | Where-Object { $_ })
    foreach ($root in @($env:ANDROID_HOME, $env:ANDROID_SDK_ROOT, (Join-Path $env:LOCALAPPDATA 'Android\Sdk'))) {
        if ($root) { $dirs += (Join-Path $root 'platform-tools') }
    }
    foreach ($dir in $dirs) {
        $candidate = Join-Path $dir 'adb.exe'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    return $null
}
if (-not $NoAdb) {
    $adb = Find-Adb
    if ($adb) {
        Write-Host "==> adb: $adb"
    } else {
        $sdk = Join-Path $env:LOCALAPPDATA 'Android\Sdk'
        $tools = Join-Path $sdk 'platform-tools'
        $tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("sidetab-adb-" + [guid]::NewGuid().ToString('N'))
        Write-Host "==> adb not found; downloading Android platform-tools to $tools"
        try {
            New-Item -ItemType Directory -Force -Path $tmp | Out-Null
            $zip = Join-Path $tmp 'platform-tools.zip'
            [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
            $ProgressPreference = 'SilentlyContinue'
            Invoke-WebRequest -UseBasicParsing -Uri 'https://dl.google.com/android/repository/platform-tools-latest-windows.zip' -OutFile $zip
            Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
            New-Item -ItemType Directory -Force -Path $sdk | Out-Null
            if (Test-Path -LiteralPath $tools) { Remove-Item -LiteralPath $tools -Recurse -Force }
            Move-Item -LiteralPath (Join-Path $tmp 'platform-tools') -Destination $tools
            $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
            if (-not (($userPath -split ';') -contains $tools)) {
                [Environment]::SetEnvironmentVariable('Path', ((@($userPath, $tools) | Where-Object { $_ }) -join ';'), 'User')
            }
            Write-Host "    $(& (Join-Path $tools 'adb.exe') version | Select-Object -First 1)"
        } catch {
            Write-Warning "Could not set up adb ($($_.Exception.Message)). USB tablets need it; Wi-Fi works without it."
        } finally {
            Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

Write-Host "==> Installed Sidetab $((Get-Item $InstalledApp).VersionInfo.ProductVersion). Open it from Start: type 'Sidetab'."
if ($Launch) {
    Start-Process -FilePath $Shortcut
}
