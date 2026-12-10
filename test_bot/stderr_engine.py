"""A minimal UCI engine used to test that engine stderr output is captured in the log."""
import sys

STDERR_MESSAGE = "stderr-engine-test-output: synthetic diagnostic line"

assert input() == "uci"


def send_command(command: str) -> None:
    """Send UCI commands to lichess-bot without output buffering."""
    print(command, flush=True)  # noqa: T201 (print() found)


send_command("id name StderrTestEngine")
send_command("id author lichess-bot tests")
send_command("uciok")

print(STDERR_MESSAGE, file=sys.stderr, flush=True)  # noqa: T201 (print() found)

while True:
    command, *_ = input().split()
    if command == "quit":
        break
    elif command == "isready":
        send_command("readyok")
