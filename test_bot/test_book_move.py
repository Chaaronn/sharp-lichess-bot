"""Tests for skipping the opening book in custom starting positions."""
from __future__ import annotations

import datetime as dt
from typing import Any, Optional, cast

import chess
import chess.engine
import chess.polyglot
import pytest
import yaml

from lib import config, engine_wrapper, model
from lib.config import Configuration
from lib.lichess_types import CONFIG_DICT_TYPE, GameEventType, GameStateType, MOVE, PlayerType
from lib.timer import Timer

TRAXLER_FEN = "r1bqk2r/pppp1Npp/2n2n2/2b1p3/2B1P3/8/PPPP1PPP/RNBQK2R b KQkq - 0 1"


def _player(name: str) -> PlayerType:
    return {"id": name, "name": name, "title": "BOT", "rating": 2500}


def make_game(*, variant_name: str = "Standard", initial_fen: Optional[str] = "startpos") -> model.Game:
    """Build a `model.Game` with the requested variant name and initial FEN."""
    state: GameStateType = {
        "type": "gameState",
        "moves": "",
        "wtime": 180000,
        "btime": 180000,
        "winc": 0,
        "binc": 0,
        "status": "started",
    }
    variant = ({"key": "fromPosition", "name": "From Position", "short": "FEN"}
               if variant_name == "From Position"
               else {"key": "standard", "name": variant_name, "short": "Std"})
    game_event: GameEventType = {
        "id": "book0001",
        "variant": variant,
        "clock": {"initial": 180000, "increment": 0},
        "speed": "blitz",
        "perf": {"name": "Blitz"},
        "rated": False,
        "createdAt": 1600000000000,
        "white": _player("me"),
        "black": _player("opp"),
        "type": "gameFull",
        "state": state,
    }
    if initial_fen is not None:
        game_event["initialFen"] = initial_fen
    return model.Game(game_event, "me", "https://lichess.org", dt.timedelta(seconds=60))


def _repo_config() -> CONFIG_DICT_TYPE:
    with open("./config.yml.default", encoding="utf-8") as config_file:
        raw_config = cast(CONFIG_DICT_TYPE, yaml.safe_load(config_file))
    config.insert_default_values(raw_config)
    return raw_config


def _polyglot_config() -> Configuration:
    raw_config = _repo_config()
    raw_config["engine"]["polyglot"]["enabled"] = True
    raw_config["engine"]["polyglot"]["book"]["standard"] = ["fake.bin"]
    return cast(Configuration, Configuration(raw_config).engine.polyglot)


class _BookEntry:
    def __init__(self, move: chess.Move, weight: int = 100) -> None:
        """Store the move and weight the fake book returns."""
        self.move = move
        self.weight = weight


class _FakeBook:
    def __init__(self, move: chess.Move) -> None:
        """Store the move this reader will return."""
        self._move = move

    def __enter__(self) -> _FakeBook:  # noqa: PYI034 (Self not available until 3.11)
        """Return this reader for a with-block."""
        return self

    def __exit__(self, *_args: object) -> None:
        """Close the fake reader."""
        return

    def find_all(self, _board: chess.Board) -> list[_BookEntry]:
        """Return the configured entry for weight normalization."""
        return [_BookEntry(self._move)]

    def weighted_choice(self, _board: chess.Board) -> _BookEntry:
        """Return the configured book entry."""
        return _BookEntry(self._move)


def _install_fake_book(monkeypatch: pytest.MonkeyPatch, move: chess.Move) -> list[str]:
    opened_books: list[str] = []

    def open_reader(book: str) -> _FakeBook:
        opened_books.append(book)
        return _FakeBook(move)

    monkeypatch.setattr(chess.polyglot, "open_reader", open_reader)
    return opened_books


class _StubEngine(engine_wrapper.EngineWrapper):
    """Engine wrapper that records searches and returns a fixed move without spawning an engine."""

    def __init__(self, draw_or_resign: Configuration, move: chess.Move) -> None:
        """Initialize the wrapper with the fixed search move."""
        super().__init__({}, draw_or_resign)
        self._move = move
        self.searched_boards: list[chess.Board] = []

    def search(self, board: chess.Board, _time_limit: chess.engine.Limit, _ponder: bool, draw_offered: bool,
               _root_moves: MOVE) -> chess.engine.PlayResult:
        """Record the searched board and return the configured move."""
        self.searched_boards.append(board.copy())
        null_score = chess.engine.PovScore(chess.engine.Mate(1), board.turn)
        info: chess.engine.InfoDict = {"string": "lichess-bot-source:Engine",
                                       "score": null_score}
        return chess.engine.PlayResult(self._move, None, info, draw_offered=draw_offered)


class _RecordingLichess:
    """Lichess client stub that records submitted moves."""

    def __init__(self) -> None:
        """Initialize empty move records."""
        self.moves: list[tuple[str, chess.engine.PlayResult]] = []
        self.resigns: list[str] = []

    def make_move(self, game_id: str, move: chess.engine.PlayResult) -> None:
        """Record a submitted move."""
        self.moves.append((game_id, move))

    def resign(self, game_id: str) -> None:
        """Record a resignation."""
        self.resigns.append(game_id)


def _no_move(*_args: object, **_kwargs: object) -> chess.engine.PlayResult:
    return chess.engine.PlayResult(None, None)


def _play_move(monkeypatch: pytest.MonkeyPatch, board: chess.Board, game: model.Game,
               engine_move: chess.Move) -> tuple[engine_wrapper.EngineWrapper, _StubEngine, _RecordingLichess]:
    monkeypatch.setattr(engine_wrapper, "get_egtb_move", _no_move)
    monkeypatch.setattr(engine_wrapper, "get_online_move", _no_move)
    raw_config = _repo_config()
    raw_config["engine"]["polyglot"]["enabled"] = True
    raw_config["engine"]["polyglot"]["book"]["standard"] = ["fake.bin"]
    engine_cfg = Configuration(raw_config).engine
    engine = _StubEngine(engine_cfg.draw_or_resign, engine_move)
    li = _RecordingLichess()
    cast(engine_wrapper.EngineWrapper, engine).play_move(board,
                                                         game,
                                                         cast(Any, li),
                                                         Timer(),
                                                         dt.timedelta(milliseconds=0),
                                                         False,
                                                         False,
                                                         dt.timedelta(0),
                                                         engine_cfg,
                                                         dt.timedelta(0))
    return cast(engine_wrapper.EngineWrapper, engine), engine, li


def test_normal_startpos_game_consults_book(monkeypatch: pytest.MonkeyPatch) -> None:
    """A normal game with initial_fen 'startpos' still gets its move from the book."""
    book_move = chess.Move.from_uci("e2e4")
    opened_books = _install_fake_book(monkeypatch, book_move)
    result = engine_wrapper.get_book_move(chess.Board(), make_game(initial_fen="startpos"), _polyglot_config())
    assert opened_books == ["fake.bin"]
    assert result.move == book_move
    assert result.info.get("string") == "lichess-bot-source:Opening Book"


def test_normal_startpos_play_move_uses_book_not_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """play_move in a normal game takes the book move and does not search the engine."""
    book_move = chess.Move.from_uci("e2e4")
    opened_books = _install_fake_book(monkeypatch, book_move)
    _stub, engine, li = _play_move(monkeypatch, chess.Board(), make_game(initial_fen="startpos"),
                                   chess.Move.from_uci("d2d4"))
    assert opened_books == ["fake.bin"]
    assert engine.searched_boards == []
    assert len(li.moves) == 1
    assert li.moves[0][1].move == book_move


def test_from_position_traxler_skips_book_and_searches_from_move_one(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A real From Position Traxler game skips the book and searches from move one."""
    opened_books = _install_fake_book(monkeypatch, chess.Move.from_uci("e2e4"))
    board = chess.Board(TRAXLER_FEN)
    engine_move = chess.Move.from_uci("d7d5")
    assert engine_move in board.legal_moves
    game = make_game(variant_name="From Position", initial_fen=TRAXLER_FEN)
    _stub, engine, li = _play_move(monkeypatch, board, game, engine_move)
    assert opened_books == []
    assert len(engine.searched_boards) == 1
    assert engine.searched_boards[0].fen() == board.fen()
    assert len(li.moves) == 1
    assert li.moves[0][1].move == engine_move


@pytest.mark.parametrize(("variant_name", "initial_fen", "expect_book"), [
    ("Standard", None, True),
    ("Standard", "startpos", True),
    ("Standard", "", True),
    ("Standard", TRAXLER_FEN, False),
    ("From Position", None, False),
    ("From Position", "startpos", False),
    ("From Position", TRAXLER_FEN, False),
])
def test_book_decision_edges(monkeypatch: pytest.MonkeyPatch, variant_name: str,
                             initial_fen: Optional[str], expect_book: bool) -> None:
    """Either a From Position variant or a non-startpos initialFen skips the book."""
    book_move = chess.Move.from_uci("e2e4")
    opened_books = _install_fake_book(monkeypatch, book_move)
    board = chess.Board(TRAXLER_FEN) if initial_fen == TRAXLER_FEN else chess.Board()
    game = make_game(variant_name=variant_name, initial_fen=initial_fen)
    result = engine_wrapper.get_book_move(board, game, _polyglot_config())
    assert opened_books == (["fake.bin"] if expect_book else [])
    assert result.move == (book_move if expect_book else None)
