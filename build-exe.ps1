<#
.SYNOPSIS
    Build a standalone Windows executable for Codex AutoSwitch using PyInstaller.

.DESCRIPTION
    Packages codex_autoswitch (WebView2 GUI + system tray + CLI core) into:
      - dist\CodexAutoSwitch.exe (single-file portable Windows executable)
      - dist\CodexAutoSwitch-v<Version>-win64.zip (release archive with config.example.json & README)

.EXAMPLE
    .\build-exe.ps1
    .\build-exe.ps1 -Version "0.3.0" -Clean
#>

[CmdletBinding()]
param(
    [string]$Version = "0.3.0",
    [switch]$Clean
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ScriptDir

function Resolve-Python {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -and (Test-Path $cmd.Source)) {
        return $cmd.Source
    }
    throw "Python 3 executable not found in PATH."
}

$PythonExe = Resolve-Python
$IconPath = Join-Path $ScriptDir "assets\app_icon.ico"
$WebDir = Join-Path $ScriptDir "codex_autoswitch\gui\web"
$PkgAssetsDir = Join-Path $ScriptDir "codex_autoswitch\assets"
$AssetsDir = Join-Path $ScriptDir "assets"

if (-not (Test-Path $IconPath)) {
    Write-Host "Generating brand icon assets..."
    & $PythonExe -m codex_autoswitch.gui.icons
}

if ($Clean) {
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $ScriptDir "build"), (Join-Path $ScriptDir "dist")
}

Write-Host "Building CodexAutoSwitch.exe (v$Version) with PyInstaller..."

$pyiArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--onefile",
    "--windowed",
    "--name", "CodexAutoSwitch",
    "--icon", $IconPath,
    "--add-data", ("{0};codex_autoswitch/gui/web" -f $WebDir),
    "--add-data", ("{0};codex_autoswitch/assets" -f $PkgAssetsDir),
    "--add-data", ("{0};assets" -f $AssetsDir),
    "--collect-all", "webview",
    "--collect-all", "clr_loader",
    "--collect-all", "pythonnet",
    "--collect-submodules", "pystray",
    "--hidden-import", "PIL._tkinter_finder",
    "--exclude-module", "PyQt5",
    "--exclude-module", "PyQt6",
    "--exclude-module", "PySide6",
    "--exclude-module", "matplotlib",
    "--exclude-module", "numpy",
    "--exclude-module", "scipy",
    "--exclude-module", "pandas",
    "--exclude-module", "IPython",
    "--exclude-module", "notebook",
    "--exclude-module", "tkinter",
    "codex_autoswitch_entry.py"
)

& $PythonExe @pyiArgs
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

$ExePath = Join-Path $ScriptDir "dist\CodexAutoSwitch.exe"
if (-not (Test-Path $ExePath)) {
    throw "Expected output executable not found: $ExePath"
}

# Create portable zip bundle containing the exe + sample config + README + LICENSE
$StageDir = Join-Path $ScriptDir "dist\portable_stage"
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $StageDir
New-Item -ItemType Directory -Path $StageDir -Force | Out-Null

Copy-Item $ExePath (Join-Path $StageDir "CodexAutoSwitch.exe")
Copy-Item (Join-Path $ScriptDir "config.example.json") (Join-Path $StageDir "config.example.json")
Copy-Item (Join-Path $ScriptDir "README.md") (Join-Path $StageDir "README.md")
if (Test-Path (Join-Path $ScriptDir "LICENSE")) {
    Copy-Item (Join-Path $ScriptDir "LICENSE") (Join-Path $StageDir "LICENSE")
}

$ZipPath = Join-Path $ScriptDir ("dist\CodexAutoSwitch-v{0}-win64.zip" -f $Version)
Remove-Item -Force -ErrorAction SilentlyContinue $ZipPath
Compress-Archive -Path (Join-Path $StageDir "*") -DestinationPath $ZipPath -CompressionLevel Optimal
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $StageDir

$exeSizeMB = [Math]::Round((Get-Item $ExePath).Length / 1MB, 2)
$zipSizeMB = [Math]::Round((Get-Item $ZipPath).Length / 1MB, 2)
Write-Host ""
Write-Host "Build succeeded!"
Write-Host ("  EXE: {0} ({1} MB)" -f $ExePath, $exeSizeMB)
Write-Host ("  ZIP: {0} ({1} MB)" -f $ZipPath, $zipSizeMB)
