"""
Scripted UCI engine for verifying ponder mismatch handling.

The runner must send `stop` plus a fresh `go`, not `ponderhit`, when the opponent's actual move differs from the
one the engine pondered.
"""
import sys

log_path = None
for arg in sys.argv[1:]:
    if arg.startswith("--log_path="):
        log_path = arg.split("=", 1)[1]

if log_path:
    open(log_path, "w", encoding="utf-8").close()

assert input() == "uci"


def send_command(command: str) -> None:
    """Send UCI commands to lichess-bot without output buffering."""
    print(command, flush=True)  # noqa: T201 (print() found)


def log(line: str) -> None:
    """Record a line received from lichess-bot so the test can assert on it."""
    if log_path:
        with open(log_path, "a", encoding="utf-8") as file:
            file.write(line + "\n")


send_command("id name PonderMismatchTestEngine")
send_command("id author lichess-bot tests")
send_command("option name Ponder type check default false")
send_command("uciok")

real_search_count = 0

while True:
    line = input()
    log(line)
    command, *rest = line.split()
    if command == "quit":
        break
    elif command == "isready":
        send_command("readyok")
    elif command == "go":
        if "ponder" in rest:
            response = input()
            log(response)
            # The whole point of this fake: the opponent played something other than the pondered move, so this
            # must be `stop`, never `ponderhit`. Assert loudly rather than silently treating it as a hit.
            assert response == "stop", f"expected stop, got: {response!r}"
            # Discarded by python-chess: it answers the cancelled ponder search, not a real move. A fresh
            # `position`/`go` for the real position follows immediately.
            send_command("bestmove e7e5")
        elif real_search_count == 0:
            real_search_count = 1
            send_command("bestmove e2e4 ponder e7e5")
        else:
            real_search_count += 1
            send_command("bestmove d2d4")
