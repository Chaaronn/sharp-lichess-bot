<#
.SYNOPSIS
    Keeps lichess-bot.py running on Windows by restarting it the moment it disappears.

.DESCRIPTION
    lichess-bot has been observed to vanish entirely on Windows with no Python traceback, no
    captured exit code, and no Windows Event Log entry (see GitHub issue #60). Because the process
    can die with zero in-process trace, nothing inside lichess-bot itself can guarantee a restart -
    an external watchdog is the only mitigation that works regardless of root cause.

    This script polls for a python.exe process whose command line contains "lichess-bot.py" (the
    same check used to confirm the process was gone when this bug was reported) and relaunches it
    immediately if it is missing. Every check and restart is timestamped in
    lichess_bot_auto_logs/watchdog.log so a future occurrence is visible without anyone having to
    notice a frozen game.

    Run this script itself under Windows Task Scheduler (see docs/WINDOWS_WATCHDOG.md) rather than
    from an interactive terminal, so the watchdog's own lifetime does not depend on a console/session
    that could be closed, logged off, or disconnected.

.PARAMETER RepoPath
    Path to the lichess-bot checkout. Defaults to the parent of this script's directory.

.PARAMETER PollSeconds
    How often to check whether the bot is still running. Defaults to 30 seconds.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\windows_watchdog.ps1
#>

param(
    [string]$RepoPath = (Split-Path -Parent $PSScriptRoot),
    [int]$PollSeconds = 30
)

$ErrorActionPreference = "Stop"

$PythonExe = Join-Path $RepoPath "venv\Scripts\python.exe"
$BotScript = Join-Path $RepoPath "lichess-bot.py"
$LogDir = Join-Path $RepoPath "lichess_bot_auto_logs"
$LogFile = Join-Path $LogDir "watchdog.log"

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

function Write-WatchdogLog {
    param([string]$Message)
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss,fff"), $Message
    Add-Content -Path $LogFile -Value $line
    Write-Host $line
}

function Test-BotRunning {
    # Identify this checkout's own bot by its resolved executable path (always absolute,
    # regardless of whether it was launched with a relative or absolute argument) plus the
    # script name, rather than matching "lichess-bot.py" alone - otherwise a second, unrelated
    # checkout running on the same machine could make this watchdog think its own bot is alive.
    $running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.ExecutablePath -and $_.ExecutablePath -eq $PythonExe -and
            $_.CommandLine -and $_.CommandLine -like "*lichess-bot.py*"
        }
    return [bool]$running
}

function Start-Bot {
    Write-WatchdogLog "Bot not running. Starting: $PythonExe $BotScript"
    Start-Process -FilePath $PythonExe -ArgumentList "`"$BotScript`"" -WorkingDirectory $RepoPath -WindowStyle Hidden
}

Write-WatchdogLog "Watchdog started. Polling every $PollSeconds seconds. Repo: $RepoPath"

while ($true) {
    if (-not (Test-BotRunning)) {
        Write-WatchdogLog "lichess-bot.py process not found."
        Start-Bot
        # Give the fresh process a little time to come up before the next check,
        # so we don't launch a second instance while the first is still starting.
        Start-Sleep -Seconds 15
    }
    Start-Sleep -Seconds $PollSeconds
}
