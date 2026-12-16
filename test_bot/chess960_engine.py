"""A minimal UCI engine used to verify Chess960 option/FEN/castling-move handling."""
import sys

bestmove = "e2e4"
log_path = None
for arg in sys.argv[1:]:
    if arg.startswith("--bestmove="):
        bestmove = arg.split("=", 1)[1]
    elif arg.startswith("--log_path="):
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


send_command("id name Chess960TestEngine")
send_command("id author lichess-bot tests")
send_command("option name UCI_Chess960 type check default false")
send_command("uciok")

while True:
    line = input()
    log(line)
    command, *_ = line.split()
    if command == "quit":
        break
    elif command == "isready":
        send_command("readyok")
    elif command == "go":
        send_command(f"bestmove {bestmove}")
