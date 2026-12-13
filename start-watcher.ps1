param(
    [switch]$Doctor,
    [switch]$Status,
    [switch]$DryRun,
    [switch]$Background,
    [switch]$Stop,
    [switch]$Logs,
    [string]$Config = "",
    [int]$Tail = 60
)

$ErrorActionPreference = "Stop"

# Ensure UTF-8 console output on Windows PowerShell 5.1
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
    # Ignore if host does not expose console encoding
}

# Resolve relative -Config consistently against the caller's working directory
if ($Config) {
    if (-not [System.IO.Path]::IsPathRooted($Config)) {
        $Config = [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $Config))
    } else {
        $Config = [System.IO.Path]::GetFullPath($Config)
    }
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DataDir = Join-Path $ScriptDir "data"
$LogsDir = Join-Path $ScriptDir "logs"
$PidFile = Join-Path $DataDir "watcher.pid"
$DefaultLogFile = Join-Path $DataDir "autoswitch.log"
$StartupErrLog = Join-Path $LogsDir "watcher-startup.err.log"

function Resolve-PythonExe {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -and (Test-Path $cmd.Source)) {
        return $cmd.Source
    }

    $candidates = @()
    if ($env:CONDA_PREFIX) {
        $candidates += (Join-Path $env:CONDA_PREFIX "python.exe")
    }
    $candidates += @(
        "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
        "$env:USERPROFILE\anaconda3\python.exe",
        "$env:USERPROFILE\miniconda3\python.exe",
        "C:\ProgramData\anaconda3\python.exe"
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path $candidate)) {
            return $candidate
        }
    }

    throw "Python 3 executable not found. Please install Python 3 or add python.exe to PATH."
}

function Get-RunningWatcherProcess {
    if (-not (Test-Path $PidFile)) {
        return $null
    }
    $raw = (Get-Content -Path $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $raw) {
        return $null
    }
    $pidNum = 0
    if (-not [int]::TryParse($raw.Trim(), [ref]$pidNum)) {
        return $null
    }
    if ($pidNum -le 0) {
        return $null
    }

    # Verify both process name and command line to prevent PID-reuse hazards.
    $cimProc = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $pidNum) -ErrorAction SilentlyContinue
    if ($null -eq $cimProc) {
        return $null
    }
    $procName = [string]$cimProc.Name
    $cmdLine = [string]$cimProc.CommandLine
    if (($procName -notmatch '^python') -or ($cmdLine -notmatch 'codex_autoswitch')) {
        return $null
    }

    $proc = Get-Process -Id $pidNum -ErrorAction SilentlyContinue
    if ($null -eq $proc) {
        return $null
    }
    return $proc
}

function Resolve-LogFilePath {
    param([string]$ConfigPath)
    $targetConfig = $ConfigPath
    if (-not $targetConfig) {
        $targetConfig = Join-Path $ScriptDir "config.json"
    }
    if (Test-Path $targetConfig) {
        try {
            $cfg = Get-Content -Path $targetConfig -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($cfg -and $cfg.log_path) {
                if ([System.IO.Path]::IsPathRooted($cfg.log_path)) {
                    return $cfg.log_path
                }
                return (Join-Path $ScriptDir $cfg.log_path)
            }
        } catch {
            # Fallback to default log path
        }
    }
    return $DefaultLogFile
}

if ($Stop) {
    $proc = Get-RunningWatcherProcess
    if ($null -eq $proc) {
        if (Test-Path $PidFile) {
            Remove-Item -Path $PidFile -Force -ErrorAction SilentlyContinue
            Write-Host "No matching codex_autoswitch watcher process running (cleared stale PID file)."
        } else {
            Write-Host "Watcher is not running."
        }
        exit 0
    }
    Write-Host ("Stopping codex_autoswitch watcher (PID={0})..." -f $proc.Id)
    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 300
    if (Test-Path $PidFile) {
        Remove-Item -Path $PidFile -Force -ErrorAction SilentlyContinue
    }
    Write-Host "Watcher stopped."
    exit 0
}

if ($Logs) {
    $logFile = Resolve-LogFilePath -ConfigPath $Config
    if (-not (Test-Path $logFile)) {
        Write-Host ("Log file not found yet: {0}" -f $logFile)
        exit 0
    }
    Get-Content -Path $logFile -Encoding UTF8 -Tail $Tail
    exit 0
}

$PythonExe = Resolve-PythonExe
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$ConfigArgs = @()
if ($Config) {
    $ConfigArgs = @("--config", $Config)
}

if ($Doctor) {
    Push-Location $ScriptDir
    try {
        & $PythonExe -m codex_autoswitch doctor @ConfigArgs
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

if ($Status) {
    Push-Location $ScriptDir
    try {
        & $PythonExe -m codex_autoswitch status @ConfigArgs
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

$WatchArgs = @("-m", "codex_autoswitch", "watch")
if ($Config) {
    $WatchArgs += @("--config", $Config)
}
if ($DryRun) {
    $WatchArgs += "--dry-run"
}

if ($Background) {
    $existing = Get-RunningWatcherProcess
    if ($null -ne $existing) {
        Write-Host ("Watcher is already running (PID={0}). Use -Stop first if you want to restart." -f $existing.Id)
        exit 0
    }

    if (-not (Test-Path $DataDir)) {
        New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
    }
    if (-not (Test-Path $LogsDir)) {
        New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
    }

    $quotedArgs = @()
    foreach ($a in $WatchArgs) {
        if ($a -match "\s") {
            $quotedArgs += ('"{0}"' -f $a.Replace('"', '\"'))
        } else {
            $quotedArgs += $a
        }
    }

    $proc = Start-Process -FilePath $PythonExe -ArgumentList $quotedArgs -WorkingDirectory $ScriptDir -WindowStyle Hidden -RedirectStandardError $StartupErrLog -PassThru
    Start-Sleep -Milliseconds 1000

    if ($proc.HasExited) {
        if (Test-Path $PidFile) {
            Remove-Item -Path $PidFile -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path $StartupErrLog) {
            $errText = Get-Content -Path $StartupErrLog -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
            if ($errText) {
                Write-Host $errText
            }
        }
        Write-Error ("Watcher exited early (exit code={0}). Check {1}" -f $proc.ExitCode, $StartupErrLog)
        exit 1
    }

    Set-Content -Path $PidFile -Value ([string]$proc.Id) -Encoding ASCII
    $logFile = Resolve-LogFilePath -ConfigPath $Config
    Write-Host ("Watcher started in background (PID={0})." -f $proc.Id)
    Write-Host ("Logs: {0}" -f $logFile)
    Write-Host "Use '.\start-watcher.ps1 -Logs' to view logs or '.\start-watcher.ps1 -Stop' to stop."
    exit 0
}

# Foreground mode
Push-Location $ScriptDir
try {
    & $PythonExe @WatchArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
