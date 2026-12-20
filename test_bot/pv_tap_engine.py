"""A minimal UCI engine that emits info PV lines for the sharp-lines tap tests."""
assert input() == "uci"


def send_command(command: str) -> None:
    """Send a UCI line to lichess-bot without output buffering."""
    print(command, flush=True)  # noqa: T201 (print() found)


send_command("id name PvTapTestEngine")
send_command("id author lichess-bot tests")
send_command("option name Sharp Margin type spin default 0 min -1000 max 1000")
send_command("uciok")

while True:
    command, *_ = input().split()
    if command == "quit":
        break
    elif command == "isready":
        send_command("readyok")
    elif command == "go":
        send_command("info depth 4 seldepth 6 score cp 25 nodes 100 time 5 pv e2e4 e7e5 g1f3")
        send_command("info depth 5 seldepth 8 score cp 37 nodes 345 time 12 pv e2e4 e7e5 g1f3 b8c6 f1b5")
        send_command("info string Sharp line chosen: e2e4 (eval: 37) -> e7e5 | Alternatives: g1f3 (37), d2d4 (20)")
        send_command("bestmove e2e4 ponder e7e5")
