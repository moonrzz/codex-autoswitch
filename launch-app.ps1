param(
    [switch]$Console,
    [switch]$DebugUI,
    [switch]$CreateDesktopShortcut,
    [string]$Config = ""
)

$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
}

if ($Config) {
    if (-not [System.IO.Path]::IsPathRooted($Config)) {
        $Config = [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $Config))
    } else {
        $Config = [System.IO.Path]::GetFullPath($Config)
    }
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$IconPath = Join-Path $ScriptDir "assets\app_icon.ico"

function Resolve-PythonBinary {
    param([switch]$PreferWindowless)

    $preferred = @()
    if ($PreferWindowless) {
        $cmdW = Get-Command pythonw -ErrorAction SilentlyContinue
        if ($cmdW -and $cmdW.Source -and (Test-Path $cmdW.Source)) {
            $preferred += $cmdW.Source
        }
        if ($env:CONDA_PREFIX) {
            $preferred += (Join-Path $env:CONDA_PREFIX "pythonw.exe")
        }
        $preferred += @(
            (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\pythonw.exe"),
            (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\pythonw.exe"),
            (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\pythonw.exe"),
            (Join-Path $env:USERPROFILE "anaconda3\pythonw.exe"),
            (Join-Path $env:USERPROFILE "miniconda3\pythonw.exe"),
            "C:\ProgramData\anaconda3\pythonw.exe"
        )
    }

    $cmdPy = Get-Command python -ErrorAction SilentlyContinue
    if ($cmdPy -and $cmdPy.Source -and (Test-Path $cmdPy.Source)) {
        $preferred += $cmdPy.Source
    }
    if ($env:CONDA_PREFIX) {
        $preferred += (Join-Path $env:CONDA_PREFIX "python.exe")
    }
    $preferred += @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"),
        (Join-Path $env:USERPROFILE "anaconda3\python.exe"),
        (Join-Path $env:USERPROFILE "miniconda3\python.exe"),
        "C:\ProgramData\anaconda3\python.exe"
    )

    foreach ($cand in $preferred) {
        if ($cand -and (Test-Path $cand)) {
            return $cand
        }
    }

    throw "Could not find pythonw.exe or python.exe. Please verify Anaconda / Python installation."
}

$GuiArgs = @("-m", "codex_autoswitch", "gui")
if ($Config) {
    $GuiArgs += @("--config", $Config)
}
if ($DebugUI) {
    $GuiArgs += "--debug"
}

if ($CreateDesktopShortcut) {
    $pythonW = Resolve-PythonBinary -PreferWindowless
    if (-not (Test-Path $IconPath)) {
        $pythonConsole = Resolve-PythonBinary
        & $pythonConsole -m codex_autoswitch.gui.icons | Out-Null
    }

    $desktopDir = [Environment]::GetFolderPath("Desktop")
    # "Codex 自动切号助手.lnk"
    $cnLabel = -join ([char]0x81EA, [char]0x52A8, [char]0x5207, [char]0x53F7, [char]0x52A9, [char]0x624B)
    $shortcutPath = Join-Path $desktopDir ("Codex " + $cnLabel + ".lnk")

    $argParts = @("-m", "codex_autoswitch", "gui")
    if ($Config) {
        $argParts += @("--config", ('"' + $Config + '"'))
    }
    if ($DebugUI) {
        $argParts += "--debug"
    }

    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($shortcutPath)
    $sc.TargetPath = $pythonW
    $sc.Arguments = ($argParts -join " ")
    $sc.WorkingDirectory = $ScriptDir
    if (Test-Path $IconPath) {
        $sc.IconLocation = "$IconPath,0"
    }
    $sc.Description = "Codex AutoSwitch Desktop App (Zero-Proxy Plan B)"
    $sc.Save()

    Write-Host "Desktop shortcut created: $shortcutPath"
    exit 0
}

Set-Location $ScriptDir

if ($Console) {
    $pythonExe = Resolve-PythonBinary
    Write-Host "Launching Codex AutoSwitch Desktop App in foreground console..."
    & $pythonExe @GuiArgs
    exit $LASTEXITCODE
}

$pythonW = Resolve-PythonBinary -PreferWindowless
$QuotedGuiArgs = @()
foreach ($a in $GuiArgs) {
    if ($a -match "\s") {
        $QuotedGuiArgs += ('"{0}"' -f $a.Replace('"', '\"'))
    } else {
        $QuotedGuiArgs += $a
    }
}
Start-Process -FilePath $pythonW -ArgumentList $QuotedGuiArgs -WorkingDirectory $ScriptDir -WindowStyle Hidden
Write-Host "Codex AutoSwitch Desktop App launched."
