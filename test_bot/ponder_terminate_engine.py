"""
A scripted UCI engine that crashes exactly once, while a `go ponder` search is outstanding.

Used to verify that the runner recovers from an engine terminating mid-ponder instead of hanging or crashing the
whole bot process. The crash is recorded in a marker file on disk, since recovery relaunches this script as a
brand-new process (via `lib.lichess_bot.play_game`'s existing `backoff` retry) that must then behave normally so
the game can actually finish -- exactly like the pre-existing `buggy_engine.py` misbehaves once, then lets the
game complete. Position state is reconstructed from each `position` command rather than counted locally, so this
script behaves correctly however many plies have already been played when the resumed process starts up.

The bot plays black against `buggy_engine.py` (as the white opponent), so the scripted replies below complete the
same short forced checkmate (`1.a3 e5 2.a4 Bc5 3.a5 Qh4 4.a6 Qxf2#`) and the game finishes quickly after recovery.
"""
import os
import sys
import chess

log_path = None
marker_path = None
for arg in sys.argv[1:]:
    if arg.startswith("--log_path="):
        log_path = arg.split("=", 1)[1]
    elif arg.startswith("--marker_path="):
        marker_path = arg.split("=", 1)[1]

crash_this_run = False
if marker_path is not None and not os.path.exists(marker_path):
    crash_this_run = True
    open(marker_path, "w", encoding="utf-8").close()
# The log file is intentionally not truncated here: a restarted process (after the crash) appends to the same
# log as the one that crashed, so the test can see both halves of the story.

assert input() == "uci"


def send_command(command: str) -> None:
    """Send UCI commands to lichess-bot without output buffering."""
    print(command, flush=True)  # noqa: T201 (print() found)


def log(line: str) -> None:
    """Record a line received from lichess-bot so the test can assert on it."""
    if log_path:
        with open(log_path, "a", encoding="utf-8") as file:
            file.write(line + "\n")


send_command("id name PonderTerminateTestEngine")
send_command("id author lichess-bot tests")
send_command("option name Ponder type check default false")
send_command("option name UseSharp type check default true")
send_command("uciok")

# Replies keyed by the number of moves already played before the bot's move (Black).
SCRIPTED_BLACK_MOVES = {
    1: "e7e5",
    3: "f8c5",
    5: "d8h4",
    7: "h4f2",
}

board = chess.Board()


def choose_move() -> chess.Move:
    """Play the scripted mating continuation when the position matches, otherwise any legal move."""
    scripted = SCRIPTED_BLACK_MOVES.get(len(board.move_stack))
    if scripted:
        move = chess.Move.from_uci(scripted)
        if move in board.legal_moves:
            return move
    return next(iter(board.legal_moves))


while True:
    line = input()
    log(line)
    command, *rest = line.split()
    if command == "quit":
        break
    elif command == "isready":
        send_command("readyok")
    elif command == "position":
        board = chess.Board()
        if "moves" in rest:
            for move_uci in rest[rest.index("moves") + 1:]:
                board.push_uci(move_uci)
    elif command == "go":
        if "ponder" in rest:
            if crash_this_run:
                # Simulate the engine dying while actively pondering, before it ever answers the `stop`/`ponderhit`
                # that would normally end this search.
                sys.exit(1)
            response = input()
            log(response)
        move = choose_move()
        ponder_board = board.copy()
        ponder_board.push(move)
        ponder_moves = list(ponder_board.legal_moves)
        if ponder_moves and "ponder" not in rest:
            send_command(f"bestmove {move.uci()} ponder {ponder_moves[0].uci()}")
        else:
            send_command(f"bestmove {move.uci()}")
