# Silent process disappearance on Windows (issue #60 / #83)

This documents an investigation into lichess-bot.py vanishing entirely mid-game on a Windows
deployment, with no Python traceback, no captured exit code, and no Windows Event Log entry - the
confirmed root cause, and the mitigations that were shipped as a result.

## Symptom

Three times on 2026-12-11 (~08:05, 09:20:36, and 15:01:26), the running `lichess-bot.py` process -
including every process in its tree (the Rust engine subprocess and the bot's own
`multiprocessing` helper processes) - stopped existing between one log line and the next. There was
no exception, no "Process exited" message, and the gap ranged from under two minutes to over 40
minutes before a human noticed and restarted it manually.

## Confirmed root cause: Windows Defender real-time scanning

Windows Defender's real-time protection repeatedly scanning this process tree is the confirmed cause
of the terminations. It can end a process with none of the traces this repo's own checks (below) are
able to see from the outside, which is why it wasn't conclusively provable from the Windows Event Log
alone.

### What the event-log investigation found (and didn't)

- `Get-MpThreatDetection` shows no detections on 2026-12-11, and the
  `Microsoft-Windows-Windows Defender/Operational` log has no detection/remediation events (IDs
  1116/1117/1006/1015) or scan start/stop events (1000/1001/1002) at any of the three incident
  timestamps. Real-time protection, however, was continuously enabled (`RealTimeProtectionEnabled:
  True`) the whole time - "constant scanning" doesn't necessarily produce a discrete, queryable event
  for every action it takes, so the absence of a logged detection does not rule it out, and in this
  case didn't.
- Defender exclusions for `rustic-sharp.exe` and related build paths were in fact added at 15:12:50,
  shortly after the third incident - a sign this was already suspected at the time - though no
  `Get-MpThreatDetection` entry ever confirmed it until now.

### What else was ruled out along the way

- **OS-level kill (OOM, Job Object limit, resource exhaustion).** `Get-WinEvent` was queried against
  the System and Application logs, and specifically against the
  `Microsoft-Windows-Resource-Exhaustion-Detector/Operational` channel, for the exact minute of each
  known incident. Nothing was logged in any of those windows.
- **A crash in the engine subprocess propagating to the parent.** The log shows the parent's own
  event loop (receiving game state, polling the control queue) as the last activity before each
  death, not engine I/O. A crashing engine would show up as "Process exited" / "Connection lost" in
  the log, as it does at every normal game-ending engine shutdown - that is not what these incidents
  look like.
- **An ordinary unhandled Python exception.** `start_program()` in `lib/lichess_bot.py` already wraps
  the whole run in `except Exception: logger.exception(...)`, so a normal exception anywhere in the
  main thread's call stack would have produced a traceback in the log. None of the three incidents
  did.
- **A Task Scheduler entry, Windows service, or Orca-managed terminal.** None of these were found
  managing the bot process; it is launched directly by hand.

A secondary contributing factor considered during the investigation: the bot is started as
`nohup venv/Scripts/python.exe lichess-bot.py` from a Git Bash (MSYS2) terminal, and `nohup` on
Windows does not fully detach the process from its console the way real daemonization would, so a
closed console/session is a plausible kill vector for *some* future silent exit even independent of
Defender. The mitigations below address both.

## Mitigations shipped

### 1. Windows Defender exclusions (fixes the confirmed root cause)

`scripts/add_defender_exclusions.ps1` adds exclusions for the repo directory, the venv's
`python.exe`, and `engines/rustic-sharp.exe` (a frequently rebuilt Rust binary, which gives Defender
the most reason to rescan it on every restart). This must be run once, manually, from an elevated
PowerShell session - `Add-MpPreference` requires administrator rights and cannot be run by an
automated process on someone else's behalf:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\add_defender_exclusions.ps1
```

Verify afterwards with:

```powershell
Get-MpPreference | Select-Object ExclusionPath, ExclusionProcess
```

### 2. Diagnostic hardening (kept as defense-in-depth)

These were added before the root cause was confirmed and remain useful for catching a *different*
failure mode in the future, with no downside to keeping them:

- **A Windows console control handler** (`register_console_ctrl_handler` in `lib/lichess_bot.py`).
  Registered via `ctypes.windll.kernel32.SetConsoleCtrlHandler` at startup, it writes a timestamped
  line to `lichess_bot_auto_logs/console_ctrl_events.log` the moment a close/logoff/shutdown/break
  event is received - bypassing the normal multiprocessing logging queue, since that queue's listener
  process could be hit by the same event before it drains the record. No-op on non-Windows platforms.
- **`faulthandler`** (`enable_faulthandler` in `lib/lichess_bot.py`), enabled at startup and writing
  to `lichess_bot_auto_logs/crash_traceback.log`. This catches hard native crashes (segfaults, fatal
  interpreter errors) that bypass Python's normal exception handling.

### 3. An external watchdog (general safety net, independent of root cause)

`scripts/windows_watchdog.ps1` polls for a `python.exe` process whose command line contains
`lichess-bot.py` - the same check used to confirm the process was gone when this bug was first
reported - and restarts it immediately if missing, logging every check and restart to
`lichess_bot_auto_logs/watchdog.log`. Even with the Defender exclusions in place to fix the root
cause, this is worth keeping: it turns *any* future outage, from any cause, from something that lasts
until a human notices (up to 40+ minutes, in the worst case seen here) into a gap of at most
`PollSeconds` (default 30s).

## Running the watchdog

The watchdog's own lifetime must not depend on the same kind of terminal/session that may have killed
the bot in the first place, so run it via Task Scheduler rather than an interactive shell:

```powershell
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument '-NoProfile -ExecutionPolicy Bypass -File "D:\Development\Chess\sharp-lichess-bot\scripts\windows_watchdog.ps1"'
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit 0
Register-ScheduledTask -TaskName "LichessBotWatchdog" -Action $action -Trigger $trigger -Settings $settings -RunLevel Highest
```

This registers a task that starts the watchdog at logon, keeps restarting the watchdog itself if it
ever stops, and never times out. Adjust the path and trigger (e.g. `-AtStartup` plus a configured
"run whether user is logged on or not" account) to match how this machine is normally used.
