# Silent process disappearance on Windows (issue #60 / #83)

This documents an investigation into lichess-bot.py vanishing entirely mid-game on a Windows
deployment, with no Python traceback, no captured exit code, and no Windows Event Log entry - and
the mitigations that were shipped as a result.

## Symptom

Three times on 2026-12-11 (~08:05, 09:20:36, and 15:01:26), the running `lichess-bot.py` process -
including every process in its tree (the Rust engine subprocess and the bot's own
`multiprocessing` helper processes) - stopped existing between one log line and the next. There was
no exception, no "Process exited" message, and the gap ranged from under two minutes to over 40
minutes before a human noticed and restarted it manually.

## What was ruled out

- **OS-level kill (OOM, Job Object limit, resource exhaustion).** `Get-WinEvent` was queried against
  the System and Application logs, and specifically against the
  `Microsoft-Windows-Resource-Exhaustion-Detector/Operational` channel, for the exact minute of each
  known incident. Nothing was logged in any of those windows.
- **Windows Defender.** `Get-MpThreatDetection` shows no detections on the day of the incidents, and
  the Defender operational log has no detection/remediation events (IDs 1116/1117/1006/1015) at any
  point on 2026-12-11. (Defender exclusions for `rustic-sharp.exe` and related build paths were added
  at 15:12:50, shortly after the second incident, as a precaution - but no detection event ever
  fired.)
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

## Most likely cause

The bot is started as `nohup venv/Scripts/python.exe lichess-bot.py` from a Git Bash (MSYS2)
terminal. `nohup` on Windows only suppresses the emulated `SIGHUP` inside the MSYS runtime layer; it
does **not** detach the underlying Win32 process from its console the way real daemonization would.

When a console window is closed, or the session hosting it logs off, hibernates, or is torn down for
any reason, Windows delivers a **console control event**
(`CTRL_CLOSE_EVENT` / `CTRL_LOGOFF_EVENT` / `CTRL_SHUTDOWN_EVENT`) to every process still attached to
that console. Python's `signal.signal()` cannot register a handler for these on Windows - only the
native `SetConsoleCtrlHandler` Win32 API can - so with no handler registered, the OS's default action
terminates the process immediately, bypassing Python's exception machinery, `finally` blocks, and
logging entirely. Because `multiprocessing` (spawn mode) does not give its child processes a new
console by default, every process in the tree - the bot, its control-stream/correspondence/logging/
pgn helper processes, and (transitively) the engine - shares that same console and can be hit by the
same event at once. That matches every observed symptom: the whole tree gone, nothing hung, and
nothing logged.

This could not be proven conclusively after the fact (Windows was not configured to audit process
creation/termination, so there's no forensic record of what closed the console each time), but it is
the only theory consistent with everything checked above, and it is directly actionable.

## Mitigations shipped

1. **A Windows console control handler** (`register_console_ctrl_handler` in `lib/lichess_bot.py`).
   Registered via `ctypes.windll.kernel32.SetConsoleCtrlHandler` at startup, it writes a timestamped
   line to `lichess_bot_auto_logs/console_ctrl_events.log` the moment a close/logoff/shutdown/break
   event is received - bypassing the normal multiprocessing logging queue, since that queue's
   listener process could be hit by the same event before it drains the record. If this is indeed the
   cause, the next occurrence will leave a trace instead of silence. This is a no-op on non-Windows
   platforms.
2. **`faulthandler`** (`enable_faulthandler` in `lib/lichess_bot.py`), enabled at startup and writing
   to `lichess_bot_auto_logs/crash_traceback.log`. This catches hard native crashes (segfaults, fatal
   interpreter errors) that bypass Python's normal exception handling - a cheap, safe addition that
   covers a different silent-death scenario than the console handler above.
3. **An external watchdog**, `scripts/windows_watchdog.ps1`, for the case where the process is killed
   in a way nothing inside it can intercept at all (e.g. a raw external `TerminateProcess` call). It
   polls for a `python.exe` process whose command line contains `lichess-bot.py` - the same check used
   to confirm the process was gone when this bug was first reported - and restarts it immediately if
   missing, logging every check and restart to `lichess_bot_auto_logs/watchdog.log`. This turns an
   outage that previously lasted until a human noticed (up to 40+ minutes) into a gap of at most
   `PollSeconds` (default 30s).

## Running the watchdog

The watchdog's own lifetime must not depend on the same kind of terminal/session that may have killed
the bot in the first place, so run it via Task Scheduler rather than an interactive shell:

```powershell
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument '-NoProfile -ExecutionPolicy Bypass -File "D:\Development\Chess\sharp-lichess-bot\scripts\windows_watchdog.ps1"'
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -Restart -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit 0
Register-ScheduledTask -TaskName "LichessBotWatchdog" -Action $action -Trigger $trigger -Settings $settings -RunLevel Highest
```

This registers a task that starts the watchdog at logon, keeps restarting the watchdog itself if it
ever stops, and never times out. Adjust the path and trigger (e.g. `-AtStartup` plus a configured
"run whether user is logged on or not" account) to match how this machine is normally used.
