<#
.SYNOPSIS
    Adds Windows Defender exclusions for lichess-bot so real-time scanning stops interfering with it.

.DESCRIPTION
    The confirmed root cause of lichess-bot.py vanishing mid-game with no trace (GitHub issue #60,
    duplicate #83) is Windows Defender's real-time protection repeatedly scanning the bot's own
    process, its venv interpreter, and the engine binary, which can terminate the process tree with
    no exception, no exit code, and no entry in the channels this repo's own event-log checks cover.

    This excludes the repo directory and the two executables Defender has the most reason to
    rescan on every restart (the venv's python.exe and engines/rustic-sharp.exe, a frequently
    rebuilt Rust binary) from real-time scanning.

    Must be run from an elevated (Run as Administrator) PowerShell session; Add-MpPreference fails
    silently otherwise. This is a one-time, local, manual setup step - it is not run by lichess-bot
    itself and cannot be run by an automated worker without admin rights on this machine.

.PARAMETER RepoPath
    Path to the lichess-bot checkout. Defaults to the parent of this script's directory.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\add_defender_exclusions.ps1
#>

param(
    [string]$RepoPath = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = "Stop"

$currentUser = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal $currentUser).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "This script must be run as Administrator (Add-MpPreference requires it)."
    exit 1
}

$venvPython = Join-Path $RepoPath "venv\Scripts\python.exe"
$engineExe = Join-Path $RepoPath "engines\rustic-sharp.exe"

Add-MpPreference -ExclusionPath $RepoPath
Add-MpPreference -ExclusionProcess $venvPython
Add-MpPreference -ExclusionProcess $engineExe

Write-Host "Added Windows Defender exclusions:"
Write-Host "  Path:    $RepoPath"
Write-Host "  Process: $venvPython"
Write-Host "  Process: $engineExe"
Write-Host ""
Write-Host "Verify with: Get-MpPreference | Select-Object ExclusionPath, ExclusionProcess"
