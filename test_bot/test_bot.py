"""Test lichess-bot."""
import pytest
import zipfile
import requests
import yaml
import chess
import chess.engine
import threading
import os
import sys
import stat
import shutil
import tarfile
import datetime
import logging
from multiprocessing import Manager
from queue import Queue
import test_bot.lichess
from lib import config, engine_wrapper, model
from lib.timer import Timer, to_seconds, seconds
from typing import Optional
from lib.engine_wrapper import test_suffix
from lib.lichess_types import CONFIG_DICT_TYPE, GameEventType
if "pytest" not in sys.modules:
    sys.exit(f"The script {os.path.basename(__file__)} should only be run by pytest.")
from lib import lichess_bot

platform = sys.platform
archive_ext = "zip" if platform == "win32" else "tar"
file_extension = ".exe" if platform == "win32" else ""


def download_sf() -> None:
    """Download Stockfish 16."""
    stockfish_path = f"./TEMP/sf{file_extension}"
    if os.path.exists(stockfish_path):
        return

    windows_linux_mac = "windows" if platform == "win32" else ("macos" if platform == "darwin" else "ubuntu")
    sf_base = f"stockfish-{windows_linux_mac}-x86-64-modern"
    archive_link = f"https://github.com/official-stockfish/Stockfish/releases/download/sf_16/{sf_base}.{archive_ext}"

    response = requests.get(archive_link, allow_redirects=True)
    response.raise_for_status()
    archive_name = f"./TEMP/sf_zip.{archive_ext}"
    with open(archive_name, "wb") as file:
        file.write(response.content)

    if archive_ext == "zip":
        with zipfile.ZipFile(archive_name, "r") as archive_ref:
            archive_ref.extractall("./TEMP/")  # noqa: S202
    else:
        with tarfile.TarFile(archive_name, "r") as archive_ref:
            archive_ref.extractall("./TEMP/", filter="data")

    exe_ext = ".exe" if platform == "win32" else ""
    shutil.copyfile(f"./TEMP/stockfish/{sf_base}{exe_ext}", stockfish_path)

    if platform != "win32":
        st = os.stat(stockfish_path)
        os.chmod(stockfish_path, st.st_mode | stat.S_IEXEC)


def download_lc0() -> None:
    """Download Leela Chess Zero 0.29.0."""
    if os.path.exists("./TEMP/lc0.exe"):
        return

    response = requests.get("https://github.com/LeelaChessZero/lc0/releases/download/v0.29.0/lc0-v0.29.0-windows-cpu-dnnl.zip",
                            allow_redirects=True)
    response.raise_for_status()
    with open("./TEMP/lc0_zip.zip", "wb") as file:
        file.write(response.content)
    with zipfile.ZipFile("./TEMP/lc0_zip.zip", "r") as zip_ref:
        zip_ref.extractall("./TEMP/")  # noqa: S202


def download_arasan() -> None:
    """Download Arasan."""
    if os.path.exists(f"./TEMP/arasan{file_extension}"):
        return
    if platform == "win32":
        response = requests.get("https://arasanchess.org/arasan24.1.zip", allow_redirects=True)
    else:
        response = requests.get("https://arasanchess.org/arasan-linux-binaries-24.2.2.tar.gz", allow_redirects=True)
    response.raise_for_status()
    with open(f"./TEMP/arasan.{archive_ext}", "wb") as file:
        file.write(response.content)
    if archive_ext == "zip":
        with zipfile.ZipFile(f"./TEMP/arasan.{archive_ext}", "r") as archive_ref:
            archive_ref.extractall("./TEMP/")  # noqa: S202
    else:
        with tarfile.TarFile(f"./TEMP/arasan.{archive_ext}", "r") as archive_ref:
            archive_ref.extractall("./TEMP/", filter="data")
    shutil.copyfile(f"./TEMP/arasanx-64{file_extension}", f"./TEMP/arasan{file_extension}")
    if platform != "win32":
        st = os.stat(f"./TEMP/arasan{file_extension}")
        os.chmod(f"./TEMP/arasan{file_extension}", st.st_mode | stat.S_IEXEC)


os.makedirs("TEMP", exist_ok=True)
logging_level = logging.DEBUG
testing_log_file_name = None
lichess_bot.logging_configurer(logging_level, testing_log_file_name, True)
logger = logging.getLogger(__name__)


class TrivialEngine:
    """A trivial engine that should be trivial to beat."""

    def play(self, board: chess.Board, *_: object) -> chess.engine.PlayResult:
        """Choose the first legal move."""
        return chess.engine.PlayResult(next(iter(board.legal_moves)), None)

    def quit(self) -> None:
        """Do nothing."""


def lichess_org_simulator(opponent_path: Optional[str],
                          move_queue: Queue[Optional[chess.Move]],
                          board_queue: Queue[chess.Board],
                          clock_queue: Queue[tuple[datetime.timedelta, datetime.timedelta, datetime.timedelta]],
                          results: Queue[bool]) -> None:
    """
    Run a mocked version of the lichess.org server to provide an opponent for a test. This opponent always plays white.

    :param opponent_path: The path to the executable of the opponent. Usually Stockfish.
    :param move_queue: An interprocess queue that supplies the moves chosen by the bot being tested.
    :param board_queue: An interprocess queue where this function sends the updated board after choosing a move.
    :param clock_queue: An interprocess queue where this function sends the updated game clock after choosing a move.
    :param results: An interprocess queue where this function sends the result of the game to the testing function.
    """
    start_time = seconds(10)
    increment = seconds(0.1)

    board = chess.Board()
    wtime = start_time
    btime = start_time

    engine = chess.engine.SimpleEngine.popen_uci(opponent_path) if opponent_path else TrivialEngine()

    while not board.is_game_over():
        if board.turn == chess.WHITE:
            if not board.move_stack:
                move = engine.play(board, chess.engine.Limit(time=1))
            else:
                move_timer = Timer()
                move = engine.play(board,
                                   chess.engine.Limit(white_clock=to_seconds(wtime - seconds(2.0)),
                                                      white_inc=to_seconds(increment),
                                                      black_clock=to_seconds(btime),
                                                      black_inc=to_seconds(increment)))
                wtime -= move_timer.time_since_reset()
                wtime += increment
            engine_move = move.move
            if engine_move is None:
                raise RuntimeError("Engine attempted to make null move.")
            board.push(engine_move)
            board_queue.put(board)
            clock_queue.put((wtime, btime, increment))
        else:
            move_timer = Timer()
            while (bot_move := move_queue.get()) is None:
                board_queue.put(board)
                clock_queue.put((wtime, btime, increment))
                move_queue.task_done()
            board.push(bot_move)
            move_queue.task_done()
            if len(board.move_stack) > 2:
                btime -= move_timer.time_since_reset()
                btime += increment

    board_queue.put(board)
    clock_queue.put((wtime, btime, increment))
    engine.quit()
    outcome = board.outcome()
    results.put(outcome is not None and outcome.winner == chess.BLACK)


def run_bot(raw_config: CONFIG_DICT_TYPE, logging_level: int, opponent_path: Optional[str] = None) -> bool:
    """
    Start lichess-bot test with a mocked version of the lichess.org site.

    :param raw_config: A dictionary of values to specify the engine to test. This engine will play as white.
    :param logging_level: The level of logging to use during the test. Usually logging.DEBUG.
    :param opponent_path: The path to the executable that will play the opponent. The opponent plays as black.
    """
    config.insert_default_values(raw_config)
    CONFIG = config.Configuration(raw_config)
    logger.info(lichess_bot.intro())
    manager = Manager()
    board_queue: Queue[chess.Board] = manager.Queue()
    clock_queue: Queue[tuple[datetime.timedelta, datetime.timedelta, datetime.timedelta]] = manager.Queue()
    move_queue: Queue[Optional[chess.Move]] = manager.Queue()
    li = test_bot.lichess.Lichess(move_queue, board_queue, clock_queue)

    user_profile = li.get_profile()
    username = user_profile["username"]
    if user_profile.get("title") != "BOT":
        return False
    logger.info(f"Welcome {username}!")
    lichess_bot.disable_restart()

    results: Queue[bool] = manager.Queue()
    thr = threading.Thread(target=lichess_org_simulator, args=[opponent_path, move_queue, board_queue, clock_queue, results])
    thr.start()
    lichess_bot.start(li, user_profile, CONFIG, logging_level, testing_log_file_name, True, one_game=True)

    result = results.get()
    results.task_done()

    results.join()
    board_queue.join()
    clock_queue.join()
    move_queue.join()

    thr.join()

    return result


@pytest.mark.timeout(180, method="thread")
def test_sf() -> None:
    """Test lichess-bot with Stockfish (UCI)."""
    with open("./config.yml.default") as file:
        CONFIG = yaml.safe_load(file)
    CONFIG["token"] = ""
    CONFIG["engine"]["dir"] = "./TEMP/"
    CONFIG["engine"]["name"] = f"sf{file_extension}"
    CONFIG["engine"]["uci_options"]["Threads"] = 1
    # `config.yml.default`'s own `ponder` now defaults to false (see #250); set it explicitly here so this test
    # keeps exercising a real pondering engine instead of silently losing that coverage.
    CONFIG["engine"]["ponder"] = True
    CONFIG["pgn_directory"] = "TEMP/sf_game_record"
    logger.info("Downloading Stockfish")
    try:
        download_sf()
    except Exception:
        logger.exception("Could not download the Stockfish chess engine")
        pytest.skip("Could not download the Stockfish chess engine")
    win = run_bot(CONFIG, logging_level)
    logger.info("Finished Testing SF")
    assert win
    assert os.path.isfile(os.path.join(CONFIG["pgn_directory"],
                                       "bo vs b - zzzzzzzz.pgn"))


@pytest.mark.timeout(180, method="thread")
def test_lc0() -> None:
    """Test lichess-bot with Leela Chess Zero (UCI)."""
    if platform != "win32":
        pytest.skip("Platform must be Windows.")
    with open("./config.yml.default") as file:
        CONFIG = yaml.safe_load(file)
    CONFIG["token"] = ""
    CONFIG["engine"]["dir"] = "./TEMP/"
    CONFIG["engine"]["working_dir"] = "./TEMP/"
    CONFIG["engine"]["name"] = "lc0.exe"
    CONFIG["engine"]["uci_options"]["Threads"] = 1
    CONFIG["engine"]["uci_options"].pop("Hash", None)
    CONFIG["engine"]["uci_options"].pop("Move Overhead", None)
    # `config.yml.default`'s own `ponder` now defaults to false (see #250); set it explicitly here so this test
    # keeps exercising a real pondering engine instead of silently losing that coverage.
    CONFIG["engine"]["ponder"] = True
    CONFIG["pgn_directory"] = "TEMP/lc0_game_record"
    logger.info("Downloading LC0")
    try:
        download_lc0()
    except Exception:
        logger.exception("Could not download the LC0 chess engine")
        pytest.skip("Could not download the LC0 chess engine")
    win = run_bot(CONFIG, logging_level)
    logger.info("Finished Testing LC0")
    assert win
    assert os.path.isfile(os.path.join(CONFIG["pgn_directory"],
                                       "bo vs b - zzzzzzzz.pgn"))


@pytest.mark.timeout(150, method="thread")
def test_arasan() -> None:
    """Test lichess-bot with Arasan (XBoard)."""
    if platform not in ("linux", "win32"):
        pytest.skip("Platform must be Windows or Linux.")
    with open("./config.yml.default") as file:
        CONFIG = yaml.safe_load(file)
    CONFIG["token"] = ""
    CONFIG["engine"]["dir"] = "./TEMP/"
    CONFIG["engine"]["working_dir"] = "./TEMP/"
    CONFIG["engine"]["protocol"] = "xboard"
    CONFIG["engine"]["name"] = f"arasan{file_extension}"
    CONFIG["engine"]["ponder"] = False
    CONFIG["pgn_directory"] = "TEMP/arasan_game_record"
    logger.info("Downloading Arasan")
    try:
        download_arasan()
    except Exception:
        logger.exception("Could not download the Arasan chess engine")
        pytest.skip("Could not download the Arasan chess engine")
    win = run_bot(CONFIG, logging_level)
    logger.info("Finished Testing Arasan")
    assert win
    assert os.path.isfile(os.path.join(CONFIG["pgn_directory"],
                                       "bo vs b - zzzzzzzz.pgn"))


@pytest.mark.timeout(180, method="thread")
def test_homemade() -> None:
    """Test lichess-bot with a homemade engine running Stockfish (Homemade)."""
    try:
        download_sf()
    except Exception:
        logger.exception("Could not download the Stockfish chess engine")
        pytest.skip("Could not download the Stockfish chess engine")

    with open("./config.yml.default") as file:
        CONFIG = yaml.safe_load(file)
    CONFIG["token"] = ""
    CONFIG["engine"]["name"] = f"Stockfish{test_suffix}"
    CONFIG["engine"]["protocol"] = "homemade"
    CONFIG["pgn_directory"] = "TEMP/homemade_game_record"
    win = run_bot(CONFIG, logging_level)
    logger.info("Finished Testing Homemade")
    assert win
    assert os.path.isfile(os.path.join(CONFIG["pgn_directory"],
                                       "bo vs b - zzzzzzzz.pgn"))


@pytest.mark.timeout(60, method="thread")
def test_buggy_engine() -> None:
    """Test lichess-bot with an engine that causes a timeout error within python-chess."""
    with open("./config.yml.default") as file:
        CONFIG = yaml.safe_load(file)
    CONFIG["token"] = ""
    CONFIG["engine"]["dir"] = "test_bot"

    def engine_path(CONFIG: CONFIG_DICT_TYPE) -> str:
        directory: str = CONFIG["engine"]["dir"]
        name: str = CONFIG["engine"]["name"].removesuffix(".py")
        path = os.path.join(directory, name)
        if platform == "win32":
            path += ".bat"
        else:
            if platform == "darwin":
                path += "_macos"
            st = os.stat(path)
            os.chmod(path, st.st_mode | stat.S_IEXEC)
        return path

    CONFIG["engine"]["name"] = "buggy_engine.py"
    CONFIG["engine"]["interpreter"] = "python" if platform == "win32" else "python3"
    CONFIG["engine"]["uci_options"] = {"go_commands": {"movetime": 100}}
    CONFIG["pgn_directory"] = "TEMP/bug_game_record"

    win = run_bot(CONFIG, logging_level, engine_path(CONFIG))
    logger.info("Finished Testing buggy engine")
    assert win
    assert os.path.isfile(os.path.join(CONFIG["pgn_directory"],
                                       "bo vs b - zzzzzzzz.pgn"))


@pytest.mark.timeout(30, method="thread")
def test_engine_stderr_logged() -> None:
    """Stderr written by the engine subprocess should be captured in the log instead of discarded or inherited."""
    log_filename = "TEMP/engine_stderr_test.log"
    lichess_bot.logging_configurer(logging.DEBUG, log_filename, True)
    try:
        raw_config: CONFIG_DICT_TYPE = {"engine": {"dir": "test_bot",
                                                   "name": "stderr_engine.py",
                                                   "protocol": "uci",
                                                   "interpreter": "python" if platform == "win32" else "python3"}}
        config.insert_default_values(raw_config)
        CONFIG = config.Configuration(raw_config)
        with engine_wrapper.create_engine(CONFIG):
            pass
    finally:
        lichess_bot.logging_configurer(logging_level, testing_log_file_name, True)

    with open(log_filename, encoding="utf-8") as file:
        log_contents = file.read()
    logger.info("Finished Testing engine stderr logging")
    assert "stderr-engine-test-output" in log_contents


@pytest.mark.timeout(30, method="thread")
def test_engine_stderr_silenced() -> None:
    """With `silence_stderr` enabled, the engine's stderr output should stay out of the normal log output."""
    log_filename = "TEMP/engine_stderr_silenced_test.log"
    lichess_bot.logging_configurer(logging.INFO, log_filename, True)
    try:
        raw_config: CONFIG_DICT_TYPE = {"engine": {"dir": "test_bot",
                                                   "name": "stderr_engine.py",
                                                   "protocol": "uci",
                                                   "interpreter": "python" if platform == "win32" else "python3",
                                                   "silence_stderr": True}}
        config.insert_default_values(raw_config)
        CONFIG = config.Configuration(raw_config)
        with engine_wrapper.create_engine(CONFIG):
            pass
    finally:
        lichess_bot.logging_configurer(logging_level, testing_log_file_name, True)

    log_contents = ""
    if os.path.isfile(log_filename):
        with open(log_filename, encoding="utf-8") as file:
            log_contents = file.read()
    logger.info("Finished Testing silenced engine stderr logging")
    assert "stderr-engine-test-output" not in log_contents


def sharp_line_engine_config(mode: str) -> config.Configuration:
    """Build a config that runs `sharp_line_engine.py` in the given mode."""
    raw_config: CONFIG_DICT_TYPE = {"engine": {"dir": "test_bot",
                                               "name": "sharp_line_engine.py",
                                               "protocol": "uci",
                                               "interpreter": "python" if platform == "win32" else "python3",
                                               "engine_options": {"mode": mode}}}
    config.insert_default_values(raw_config)
    return config.Configuration(raw_config)


@pytest.mark.timeout(30, method="thread")
def test_sharp_line_chosen_captured_from_info_string() -> None:
    """A "Sharp line chosen" info string should capture move, eval, continuation, and first alternative."""
    with engine_wrapper.create_engine(sharp_line_engine_config("matching")) as engine:
        result = engine.search(chess.Board(), chess.engine.Limit(time=0.1), False, False, [])
    logger.info("Finished testing that a sharp line chosen info string is captured")
    assert result.move == chess.Move.from_uci("e2e4")
    assert engine.sharp_line_chosen == engine_wrapper.SharpLineChoice("e2e4", -37, "e7e5", "g1f3", -37)


@pytest.mark.timeout(30, method="thread")
def test_other_sharp_lines_available_does_not_trigger_capture() -> None:
    """An "Other sharp lines available" info string alone should not be treated as a chosen sharp line."""
    with engine_wrapper.create_engine(sharp_line_engine_config("alternatives_only")) as engine:
        engine.search(chess.Board(), chess.engine.Limit(time=0.1), False, False, [])
    logger.info("Finished testing that an alternatives-only info string does not trigger a capture")
    assert engine.sharp_line_chosen is None


@pytest.mark.timeout(30, method="thread")
def test_cancelled_ponder_does_not_leak_a_stale_sharp_line() -> None:
    """
    A sharp line announced while a cancelled ponder search winds down must not leak into the next search.

    This reproduces a stray "Sharp line chosen" info string emitted by the engine as it stops a ponder search
    whose prediction didn't match the opponent's actual move, before the next (real) search has even begun.
    """
    raw_config: CONFIG_DICT_TYPE = {"engine": {"dir": "test_bot",
                                               "name": "ponder_sharp_line_engine.py",
                                               "protocol": "uci",
                                               "interpreter": "python" if platform == "win32" else "python3"}}
    config.insert_default_values(raw_config)
    CONFIG = config.Configuration(raw_config)
    with engine_wrapper.create_engine(CONFIG) as engine:
        board = chess.Board()
        first = engine.search(board, chess.engine.Limit(time=0.1), True, False, [])
        assert first.move == chess.Move.from_uci("e2e4")
        board.push(first.move)
        board.push(chess.Move.from_uci("c7c5"))  # The opponent didn't play the move the engine pondered on.
        second = engine.search(board, chess.engine.Limit(time=0.1), False, False, [])
    logger.info("Finished testing that a cancelled ponder's stray sharp line doesn't leak into the next search")
    assert second.move == chess.Move.from_uci("g1f3")
    assert engine.sharp_line_chosen is None


@pytest.mark.timeout(30, method="thread")
def test_ponderhit_reuses_the_ponder_search_without_double_counting_either_clock() -> None:
    """
    When the opponent plays the pondered move, the runner must send `ponderhit`, never `stop` plus a fresh `go`.

    This is the ponder-protocol path from issue #250's acceptance criteria: a correct prediction. python-chess's
    `ponderhit` handling (which this exercises, not reimplements) keeps the already-running search instead of
    starting a new one, and never re-sends the clocks the caller passes in for that second `search()` call --
    it keeps counting from the clocks it adjusted and sent alongside the original `go ponder`. The fake engine
    below asserts `ponderhit` is what it receives, so a regression to `stop` fails loudly here rather than
    silently falling back to a slower, but still "working", path.
    """
    log_path = "TEMP/ponder_hit_engine_commands.log"
    raw_config: CONFIG_DICT_TYPE = {"engine": {"dir": "test_bot",
                                               "name": "ponder_hit_engine.py",
                                               "protocol": "uci",
                                               "interpreter": "python" if platform == "win32" else "python3",
                                               "engine_options": {"log_path": log_path}}}
    config.insert_default_values(raw_config)
    CONFIG = config.Configuration(raw_config)
    # A `PlayResult`, not a list, means "no root_moves restriction" -- an empty list instead would make
    # python-chess append a stray `searchmoves 0000` to every logged `go` line (see `chess.engine.Protocol._go`).
    no_root_moves = chess.engine.PlayResult(None, None)
    with engine_wrapper.create_engine(CONFIG) as engine:
        board = chess.Board()
        first_limit = chess.engine.Limit(white_clock=60.0, black_clock=60.0, white_inc=2.0, black_inc=2.0)
        first = engine.search(board, first_limit, True, False, no_root_moves)
        assert first.move == chess.Move.from_uci("e2e4")
        board.push(first.move)
        board.push(chess.Move.from_uci("e7e5"))  # The opponent played exactly the move that was pondered.
        # These are deliberately different from what the engine already has internally. If `ponderhit` is used
        # (as it must be), they're never sent to the engine at all -- proven below by there being no third `go`.
        second_limit = chess.engine.Limit(white_clock=1.0, black_clock=1.0, white_inc=2.0, black_inc=2.0)
        second = engine.search(board, second_limit, True, False, no_root_moves)
    logger.info("Finished testing that a ponderhit reuses the ponder search instead of restarting it")
    assert second.move == chess.Move.from_uci("g1f3")

    with open(log_path, encoding="utf-8") as file:
        commands = file.read().splitlines()
    assert commands.count("ponderhit") == 1
    assert "stop" not in commands

    go_lines = [line for line in commands if line.startswith("go")]
    # Only the first real `go` and the ponder `go` are ever sent -- no third `go` for `second_limit`, confirming
    # the ponderhit path was taken instead of a fresh search that could double-count the pondering time.
    assert len(go_lines) == 2
    assert go_lines[0] == "go wtime 60000 btime 60000 winc 2000 binc 2000"

    ponder_go = go_lines[1].split()
    assert ponder_go[1] == "ponder"
    # Black isn't the side pondering (White is, after e2e4 e7e5), so its clock only gets the increment added --
    # no time-used subtraction. If this were double-counted against the side NOT searching, it would be lower.
    assert int(ponder_go[ponder_go.index("btime") + 1]) == 62000
    # White's clock gets the increment too, minus the (small) time actually spent on the first real search.
    white_ponder_clock = int(ponder_go[ponder_go.index("wtime") + 1])
    assert 58000 <= white_ponder_clock <= 62000


@pytest.mark.timeout(30, method="thread")
def test_ponder_mismatch_sends_stop_then_a_fresh_go_with_the_real_clocks() -> None:
    """
    A ponder mismatch must `stop` the ponder search and restart with the real clocks.

    When the opponent plays something other than the pondered move, the runner must `stop` the ponder search and
    issue a fresh `go` for the real position -- carrying the real, server-reported clocks for both sides, not a
    stale or further-adjusted estimate.

    This is the ponder-protocol path from issue #250's acceptance criteria: a mismatch. The fake engine below
    asserts `stop` is what it receives after `go ponder`, so a regression to `ponderhit` fails loudly here.
    """
    log_path = "TEMP/ponder_mismatch_engine_commands.log"
    raw_config: CONFIG_DICT_TYPE = {"engine": {"dir": "test_bot",
                                               "name": "ponder_mismatch_engine.py",
                                               "protocol": "uci",
                                               "interpreter": "python" if platform == "win32" else "python3",
                                               "engine_options": {"log_path": log_path}}}
    config.insert_default_values(raw_config)
    CONFIG = config.Configuration(raw_config)
    no_root_moves = chess.engine.PlayResult(None, None)
    with engine_wrapper.create_engine(CONFIG) as engine:
        board = chess.Board()
        first_limit = chess.engine.Limit(white_clock=60.0, black_clock=60.0, white_inc=2.0, black_inc=2.0)
        first = engine.search(board, first_limit, True, False, no_root_moves)
        assert first.move == chess.Move.from_uci("e2e4")
        board.push(first.move)
        board.push(chess.Move.from_uci("c7c5"))  # The opponent didn't play the pondered e7e5.
        # `ponder=True` here too -- in real play, `can_ponder` stays whatever the config/time-control decided for
        # the whole game and isn't toggled per move, so what decides stop-vs-ponderhit is the board match, not
        # this flag. Passing False here would force a `stop` regardless of the board, testing the wrong thing.
        # The real, server-reported clocks for both sides after the opponent's actual move.
        second_limit = chess.engine.Limit(white_clock=58.0, black_clock=55.0, white_inc=2.0, black_inc=2.0)
        second = engine.search(board, second_limit, True, False, no_root_moves)
    logger.info("Finished testing that a ponder mismatch restarts the search with the real clocks")
    assert second.move == chess.Move.from_uci("d2d4")

    with open(log_path, encoding="utf-8") as file:
        commands = file.read().splitlines()
    assert commands.count("stop") == 1
    assert "ponderhit" not in commands

    go_lines = [line for line in commands if line.startswith("go")]
    # The first real `go`, the `go ponder` it triggers, and the fresh `go` after the mismatch -- no more.
    assert len(go_lines) == 3
    assert go_lines[0] == "go wtime 60000 btime 60000 winc 2000 binc 2000"
    assert go_lines[1].startswith("go ponder wtime")
    # The fresh `go` after the mismatch must carry exactly `second_limit` -- not the stale ponder-phase estimate,
    # and not decremented a second time for time already accounted for during the (discarded) ponder search.
    assert go_lines[2] == "go wtime 58000 btime 55000 winc 2000 binc 2000"


@pytest.mark.timeout(90, method="thread")
def test_engine_terminating_while_pondering_does_not_hang_or_crash_the_runner() -> None:
    """
    An engine that dies while a `go ponder` search is outstanding must not hang or crash the whole bot process.

    `lib.lichess_bot.play_game` is wrapped in a `backoff` retry already relied on for exactly this kind of
    misbehavior (see `test_buggy_engine`), so a `chess.engine.EngineTerminatedError` raised mid-ponder should
    simply restart the engine subprocess and let the game continue to a normal conclusion, rather than hanging
    or taking down the bot.
    """
    log_path = "TEMP/ponder_terminate_engine_commands.log"
    marker_path = "TEMP/ponder_terminate_engine_crashed_once.marker"
    for path in (log_path, marker_path):
        if os.path.exists(path):
            os.remove(path)

    with open("./config.yml.default") as file:
        CONFIG = yaml.safe_load(file)
    CONFIG["token"] = ""
    CONFIG["engine"]["dir"] = "test_bot"
    CONFIG["engine"]["name"] = "ponder_terminate_engine.py"
    CONFIG["engine"]["interpreter"] = "python" if platform == "win32" else "python3"
    CONFIG["engine"]["ponder"] = True
    CONFIG["engine"]["engine_options"] = {"log_path": log_path, "marker_path": marker_path}
    # The fake engine only advertises the `Ponder` UCI option; drop the Stockfish-oriented defaults (Move Overhead,
    # Threads, Hash, SyzygyPath, UCI_ShowWDL) that `config.yml.default` configures so engine startup succeeds.
    CONFIG["engine"]["uci_options"] = {}
    CONFIG["pgn_directory"] = "TEMP/ponder_terminate_game_record"

    # Use the existing scripted buggy_engine.py as the white opponent so the game reaches checkmate quickly.
    opponent_name = "buggy_engine" + (".bat" if platform == "win32" else ("_macos" if platform == "darwin" else ""))
    opponent_path = os.path.join("test_bot", opponent_name)
    if platform not in ("win32", "darwin"):
        st = os.stat(opponent_path)
        os.chmod(opponent_path, st.st_mode | stat.S_IEXEC)

    win = run_bot(CONFIG, logging_level, opponent_path)
    logger.info("Finished testing that an engine terminating mid-ponder doesn't hang or crash the runner")
    assert win
    assert os.path.isfile(os.path.join(CONFIG["pgn_directory"], "bo vs b - zzzzzzzz.pgn"))

    with open(log_path, encoding="utf-8") as file:
        commands = file.read().splitlines()
    assert any(line.startswith("go ponder") for line in commands)
    assert os.path.exists(marker_path)


def test_sharp_line_chat_text_for_the_played_move() -> None:
    """A multiline chat message is built when the move actually played is the chosen sharp line."""
    board = chess.Board()
    sharp_line = engine_wrapper.SharpLineChoice("e2e4", -37, "e7e5", "g1f3", -37)
    move = chess.engine.PlayResult(chess.Move.from_uci("e2e4"), None)
    expected = "Sharp move\ne4 - e5 (-0.37)\nActual best move was Nf3 (-0.37)"
    assert engine_wrapper.sharp_line_chat_text(sharp_line, board, move) == expected


def test_sharp_line_chat_text_for_a_different_played_move() -> None:
    """No chat message is built if the move actually played differs from the chosen sharp line."""
    board = chess.Board()
    sharp_line = engine_wrapper.SharpLineChoice("e2e4", -37, "e7e5", "g1f3", -37)
    move = chess.engine.PlayResult(chess.Move.from_uci("d2d4"), None)
    assert engine_wrapper.sharp_line_chat_text(sharp_line, board, move) is None


def test_sharp_line_chat_text_without_a_sharp_line() -> None:
    """No chat message is built if no sharp line was chosen during the search."""
    board = chess.Board()
    move = chess.engine.PlayResult(chess.Move.from_uci("e2e4"), None)
    assert engine_wrapper.sharp_line_chat_text(None, board, move) is None


def chess960_engine_config(bestmove: str, log_path: str) -> config.Configuration:
    """Build a config that runs `chess960_engine.py`, a fake engine that advertises `UCI_Chess960`."""
    raw_config: CONFIG_DICT_TYPE = {"engine": {"dir": "test_bot",
                                               "name": "chess960_engine.py",
                                               "protocol": "uci",
                                               "interpreter": "python" if platform == "win32" else "python3",
                                               "engine_options": {"bestmove": bestmove, "log_path": log_path}}}
    config.insert_default_values(raw_config)
    return config.Configuration(raw_config)


@pytest.mark.timeout(30, method="thread")
def test_chess960_sends_uci_chess960_true_and_round_trips_castling_move() -> None:
    """
    Check Chess960 option, FEN, and castling move handling.

    For a Chess960 game, the engine should be told `UCI_Chess960=true`, receive the shredder-FEN starting
    position, and the castling move it returns should round-trip, unchanged, into the king-captures-rook UCI
    notation that `Lichess.make_move` sends to the lichess.org API (`str(move.move)`).
    """
    log_path = "TEMP/chess960_engine_commands.log"

    # A non-standard (960) king/rook placement with the path between them already clear, so a castling move is
    # legal immediately. The exact starting arrangement doesn't matter here, only that it's asymmetric (so the
    # shredder FEN differs from a classical FEN) and that `chess960=True` governs castling notation.
    chess960_fen = "3k4/8/8/8/8/8/8/R2K1R2 w KQ - 0 1"
    board = chess.Board(chess960_fen, chess960=True)
    castling_moves = [move for move in board.legal_moves if board.is_castling(move)]
    assert castling_moves, "test FEN should have an immediately legal castling move"
    kingside_move = next(move for move in castling_moves if board.is_kingside_castling(move))

    with engine_wrapper.create_engine(chess960_engine_config(kingside_move.uci(), log_path)) as engine:
        result = engine.search(board, chess.engine.Limit(time=0.1), False, False, [])

    logger.info("Finished testing Chess960 UCI_Chess960 option and castling move round trip")
    assert result.move == kingside_move
    # This is exactly what `Lichess.make_move` sends to the lichess.org API for the played move.
    assert str(result.move) == kingside_move.uci() == "d1f1"

    with open(log_path, encoding="utf-8") as file:
        commands = file.read().splitlines()
    assert "setoption name UCI_Chess960 value true" in commands

    position_commands = [line for line in commands if line.startswith("position fen")]
    assert len(position_commands) == 1
    sent_fen = position_commands[0].removeprefix("position fen ")
    sent_board = chess.Board(sent_fen, chess960=True)
    assert sent_board.fen() == board.fen()
    assert sent_board.chess960


@pytest.mark.timeout(30, method="thread")
def test_classical_game_sends_uci_chess960_false_and_uses_startpos() -> None:
    """
    Regression test: a classical game must still use `position startpos` and must never resolve to Chess960.

    Even against an engine that advertises `UCI_Chess960` (as sharp-rustic now does), a classical game must set
    the option to its default `false` and send the plain starting position, exactly as before this change.
    """
    log_path = "TEMP/classical_engine_commands.log"
    board = chess.Board()

    with engine_wrapper.create_engine(chess960_engine_config("e2e4", log_path)) as engine:
        result = engine.search(board, chess.engine.Limit(time=0.1), False, False, [])

    logger.info("Finished testing that a classical game's engine options are unchanged")
    assert result.move == chess.Move.from_uci("e2e4")
    assert str(result.move) == "e2e4"

    with open(log_path, encoding="utf-8") as file:
        commands = file.read().splitlines()
    # `UCI_Chess960` already defaults to false on the engine side, so python-chess never has to send an explicit
    # `setoption` for it here -- exactly as before this change, since classical games never touched that option.
    assert not any("UCI_Chess960" in line for line in commands)
    assert "position startpos" in commands
    assert not any(line.startswith("position fen") for line in commands)


def test_get_book_move_skips_chess960_even_if_a_chess960_book_is_configured() -> None:
    """
    Regression + Chess960 test for the opening book: classical book lookup is unchanged; Chess960 is always skipped.

    No polyglot book is maintained for Chess960 positions, so the book is explicitly skipped for Chess960 games,
    even if a (hypothetical) "chess960" book is configured -- rather than relying on it being absent.
    """
    opening_fen = "rn1q1rk1/pbp1bpp1/1p2pn1p/3p4/2PP3B/2N1PN2/PP2BPPP/R2QK2R w KQ - 2 9"
    raw_config: CONFIG_DICT_TYPE = {"engine": {"polyglot": {"enabled": True,
                                                            "book": {"standard": ["TEMP/gm2001.bin"],
                                                                     "chess960": ["TEMP/gm2001.bin"]}}}}
    config.insert_default_values(raw_config)
    polyglot_cfg = config.Configuration(raw_config).engine.polyglot
    game_event: GameEventType = {"id": "zzzzzzzz",
                                 "variant": {"key": "standard", "name": "Standard", "short": "Std"},
                                 "clock": {"initial": 60000, "increment": 2000}, "speed": "bullet",
                                 "perf": {"name": "Bullet"}, "rated": True, "createdAt": 1600000000000,
                                 "white": {"id": "bo", "name": "bo", "title": "BOT", "rating": 3000},
                                 "black": {"id": "b", "name": "b", "title": "BOT", "rating": 3000, "provisional": True},
                                 "initialFen": "startpos", "type": "gameFull",
                                 "state": {"type": "gameState", "moves": "", "wtime": 1000000, "btime": 1000000,
                                           "winc": 2000, "binc": 2000, "status": "started"}}
    game = model.Game(game_event, "b", "https://lichess.org", datetime.timedelta(seconds=60))

    if not os.path.exists("TEMP/gm2001.bin"):
        response = requests.get("https://github.com/gmcheems-org/free-opening-books/raw/main/books/bin/gm2001.bin",
                                allow_redirects=True)
        response.raise_for_status()
        with open("TEMP/gm2001.bin", "wb") as file:
            file.write(response.content)

    # Same position/book combination returns a move for a classical game (unchanged, pre-existing behavior)...
    classical_move = engine_wrapper.get_book_move(chess.Board(opening_fen), game, polyglot_cfg).move
    assert classical_move == chess.Move.from_uci("h4f6")

    # ...but is explicitly skipped for a Chess960 game, even though a "chess960" book is configured.
    chess960_move = engine_wrapper.get_book_move(chess.Board(opening_fen, chess960=True), game, polyglot_cfg).move
    assert chess960_move is None
