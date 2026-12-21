"""Tests for accepting pending draw offers from higher-rated opponents."""
from __future__ import annotations

import datetime
from typing import Any, Optional, cast

import chess
import chess.engine
import pytest
import yaml

from lib import config, engine_wrapper, model
from lib.config import Configuration
from lib.lichess_types import CONFIG_DICT_TYPE, GameEventType, GameStateType, MOVE, PlayerType
from lib.timer import Timer


def _player(name: str, rating: Optional[int], provisional: bool = False) -> PlayerType:
    info: PlayerType = {"id": name, "name": name, "title": "BOT"}
    if rating is not None:
        info["rating"] = rating
    if provisional:
        info["provisional"] = True
    return info


def _game(*, opponent_rating: Optional[int] = 2900, my_rating: Optional[int] = 2500,
          opponent_provisional: bool = False, draw_pending: bool = True) -> model.Game:
    state: GameStateType = {
        "type": "gameState",
        "moves": "",
        "wtime": 60000,
        "btime": 60000,
        "winc": 0,
        "binc": 0,
        "status": "started",
    }
    if draw_pending:
        state["bdraw"] = True
    game_event: GameEventType = {
        "id": "draw0001",
        "variant": {"key": "standard", "name": "Standard", "short": "Std"},
        "clock": {"initial": 60000, "increment": 0},
        "speed": "bullet",
        "perf": {"name": "Bullet"},
        "rated": True,
        "createdAt": 1600000000000,
        "white": _player("me", my_rating),
        "black": _player("opp", opponent_rating, opponent_provisional),
        "initialFen": "startpos",
        "type": "gameFull",
        "state": state,
    }
    return model.Game(game_event, "me", "https://lichess.org", datetime.timedelta(seconds=60))


def _draw_or_resign_config(**overrides: object) -> Configuration:
    settings: CONFIG_DICT_TYPE = {
        "offer_draw_enabled": False,
        "offer_draw_for_egtb_zero": False,
        "offer_draw_moves": 5,
        "offer_draw_score": 0,
        "offer_draw_pieces": 10,
        "resign_enabled": False,
        "resign_for_egtb_minus_two": False,
        "resign_moves": 3,
        "resign_score": -1000,
        "accept_draw_enabled": True,
        "accept_draw_score": 100,
        "accept_draw_higher_rated_only": True,
    }
    settings.update(overrides)
    return Configuration(settings)


def _wrapper(**overrides: object) -> engine_wrapper.EngineWrapper:
    return engine_wrapper.EngineWrapper({}, _draw_or_resign_config(**overrides))


def _result(*, score_cp: Optional[int] = None, mate: Optional[int] = None, include_score: bool = True,
            turn: chess.Color = chess.WHITE, move_uci: str = "e2e4") -> chess.engine.PlayResult:
    info: chess.engine.InfoDict = {}
    if include_score:
        engine_score: chess.engine.Score
        if mate is not None:
            engine_score = chess.engine.Mate(mate)
        else:
            engine_score = chess.engine.Cp(score_cp if score_cp is not None else 0)
        info["score"] = chess.engine.PovScore(engine_score, turn)
    return chess.engine.PlayResult(chess.Move.from_uci(move_uci), None, info)


def _repo_config() -> CONFIG_DICT_TYPE:
    with open("./config.yml.default", encoding="utf-8") as config_file:
        raw_config = cast(CONFIG_DICT_TYPE, yaml.safe_load(config_file))
    config.insert_default_values(raw_config)
    return raw_config


def test_accept_draw_defaults_are_disabled_in_repo_config() -> None:
    """The repo defaults keep accepting draws disabled with the specified defaults."""
    repo_settings = _repo_config()["engine"]["draw_or_resign"]
    assert repo_settings["accept_draw_enabled"] is False
    assert repo_settings["accept_draw_score"] == 100
    assert repo_settings["accept_draw_higher_rated_only"] is True

    inserted: CONFIG_DICT_TYPE = {}
    config.insert_default_values(inserted)
    inserted_settings = inserted["engine"]["draw_or_resign"]
    assert inserted_settings["accept_draw_enabled"] is False
    assert inserted_settings["accept_draw_score"] == 100
    assert inserted_settings["accept_draw_higher_rated_only"] is True


def test_accepts_pending_draw_offer_when_higher_rated_and_losing() -> None:
    """A losing score against a higher-rated opponent accepts the pending offer."""
    result = _result(score_cp=-250)
    _wrapper().accept_draw_offer(result, _game())
    assert result.draw_offered


@pytest.mark.parametrize("score_cp", [0, 80])
def test_accepts_pending_draw_offer_at_equal_or_slight_edge(score_cp: int) -> None:
    """Equal and slightly better scores within accept_draw_score accept the pending offer."""
    result = _result(score_cp=score_cp)
    _wrapper().accept_draw_offer(result, _game())
    assert result.draw_offered


def test_refuses_pending_draw_offer_when_winning() -> None:
    """A clearly winning score refuses the pending draw offer."""
    result = _result(score_cp=150)
    _wrapper().accept_draw_offer(result, _game())
    assert not result.draw_offered


def test_refuses_pending_draw_offer_when_we_have_forced_mate() -> None:
    """A forced mate for us refuses the pending draw offer."""
    result = _result(mate=3)
    _wrapper().accept_draw_offer(result, _game())
    assert not result.draw_offered


def test_accepts_pending_draw_offer_when_forced_mate_against_us() -> None:
    """A forced mate against us accepts the pending draw offer."""
    result = _result(mate=-3)
    _wrapper().accept_draw_offer(result, _game())
    assert result.draw_offered


@pytest.mark.parametrize("opponent_rating", [2400, 2500])
def test_refuses_pending_draw_offer_against_lower_or_equal_rated(opponent_rating: int) -> None:
    """Lower-rated and equal-rated opponents' draw offers are refused."""
    result = _result(score_cp=-250)
    _wrapper().accept_draw_offer(result, _game(opponent_rating=opponent_rating, my_rating=2500))
    assert not result.draw_offered


@pytest.mark.parametrize(("opponent_rating", "opponent_provisional"),
                         [(None, False), (2900, True)])
def test_refuses_pending_draw_offer_when_opponent_rating_missing_or_provisional(
        opponent_rating: Optional[int], opponent_provisional: bool) -> None:
    """A missing or provisional opponent rating refuses the pending draw offer."""
    result = _result(score_cp=-250)
    _wrapper().accept_draw_offer(result, _game(opponent_rating=opponent_rating,
                                               opponent_provisional=opponent_provisional))
    assert not result.draw_offered


def test_refuses_pending_draw_offer_when_own_rating_missing() -> None:
    """A missing own rating refuses the pending draw offer."""
    result = _result(score_cp=-250)
    _wrapper().accept_draw_offer(result, _game(my_rating=None))
    assert not result.draw_offered


def test_refuses_pending_draw_offer_when_result_has_no_score() -> None:
    """A missing score in the search info refuses safely instead of crashing."""
    result = _result(include_score=False)
    _wrapper().accept_draw_offer(result, _game())
    assert not result.draw_offered


def test_no_pending_draw_offer_never_offers_draw() -> None:
    """With no pending opponent offer, the accept path never proactively offers a draw."""
    result = _result(score_cp=-250)
    _wrapper().accept_draw_offer(result, _game(draw_pending=False))
    assert not result.draw_offered


def test_accept_draw_disabled_ignores_pending_offer() -> None:
    """When accept_draw_enabled is false, a pending offer is not accepted."""
    result = _result(score_cp=-250)
    _wrapper(accept_draw_enabled=False).accept_draw_offer(result, _game())
    assert not result.draw_offered


def test_accepts_pending_draw_offer_without_piece_or_move_requirements() -> None:
    """Accepting does not depend on the stock offer_draw_pieces or offer_draw_moves settings."""
    result = _result(score_cp=0)
    _wrapper(offer_draw_enabled=False, offer_draw_moves=100, offer_draw_pieces=0).accept_draw_offer(result, _game())
    assert result.draw_offered


def test_accepts_pending_draw_offer_from_lower_rated_when_rating_gate_disabled() -> None:
    """Disabling accept_draw_higher_rated_only accepts a pending offer regardless of rating."""
    result = _result(score_cp=-250)
    _wrapper(accept_draw_higher_rated_only=False).accept_draw_offer(result, _game(opponent_rating=2000))
    assert result.draw_offered


def test_uses_our_side_to_move_score_when_playing_black() -> None:
    """The score threshold uses our own side-to-move perspective, including as Black."""
    result = _result(score_cp=-250, turn=chess.BLACK)
    _wrapper().accept_draw_offer(result, _game())
    assert result.draw_offered


def test_accepts_pending_draw_offer_clears_resigned() -> None:
    """Accepting a draw always clears a resign flag set by the stock resign path."""
    result = _result(score_cp=-1200)
    result.resigned = True
    _wrapper().accept_draw_offer(result, _game())
    assert result.draw_offered
    assert not result.resigned


def test_refused_pending_draw_offer_preserves_resigned() -> None:
    """Refusing a draw offer does not clear a resign flag set by the stock resign path."""
    result = _result(score_cp=150)
    result.resigned = True
    _wrapper().accept_draw_offer(result, _game())
    assert not result.draw_offered
    assert result.resigned


def test_no_pending_offer_leaves_proactive_draw_offer_untouched() -> None:
    """A proactive draw offer already set by the stock path is left alone when no offer is pending."""
    wrapper = _wrapper(offer_draw_enabled=True, offer_draw_moves=1, offer_draw_score=250, offer_draw_pieces=32)
    wrapper.scores.append(chess.engine.PovScore(chess.engine.Cp(-250), chess.WHITE))
    result = _result(score_cp=-250)
    wrapper.offer_draw_or_resign(result, chess.Board())
    assert result.draw_offered
    wrapper.accept_draw_offer(result, _game(draw_pending=False))
    assert result.draw_offered


class _StubEngine(engine_wrapper.EngineWrapper):
    """Engine wrapper that returns a fixed search result without spawning an engine."""

    def __init__(self, draw_or_resign: Configuration, search_result: chess.engine.PlayResult) -> None:
        super().__init__({}, draw_or_resign)
        self._search_result = search_result

    def search(self, board: chess.Board, _time_limit: chess.engine.Limit, _ponder: bool, draw_offered: bool,
               _root_moves: MOVE) -> chess.engine.PlayResult:
        self.received_draw_offered = draw_offered
        null_score = chess.engine.PovScore(chess.engine.Mate(1), board.turn)
        self.scores.append(self._search_result.info.get("score", null_score))
        return self.offer_draw_or_resign(self._search_result, board)


class _RecordingLichess:
    """Lichess client stub that records submitted moves and resignations."""

    def __init__(self) -> None:
        self.moves: list[tuple[str, chess.engine.PlayResult]] = []
        self.resigns: list[str] = []

    def make_move(self, game_id: str, move: chess.engine.PlayResult) -> None:
        self.moves.append((game_id, move))

    def resign(self, game_id: str) -> None:
        self.resigns.append(game_id)


def _play_stub_move(monkeypatch: pytest.MonkeyPatch, game: model.Game, result: chess.engine.PlayResult, *,
                    board: Optional[chess.Board] = None, existing_scores: Optional[list[chess.engine.PovScore]] = None,
                    draw_or_resign_overrides: Optional[dict[str, object]] = None
                    ) -> tuple[chess.engine.PlayResult, _RecordingLichess]:
    def no_move(*_args: object, **_kwargs: object) -> chess.engine.PlayResult:
        return chess.engine.PlayResult(None, None)

    monkeypatch.setattr(engine_wrapper, "get_book_move", no_move)
    monkeypatch.setattr(engine_wrapper, "get_egtb_move", no_move)
    monkeypatch.setattr(engine_wrapper, "get_online_move", no_move)

    raw_config = _repo_config()
    raw_config["engine"]["draw_or_resign"]["accept_draw_enabled"] = True
    if draw_or_resign_overrides:
        raw_config["engine"]["draw_or_resign"].update(draw_or_resign_overrides)
    engine_cfg = Configuration(raw_config).engine
    engine = _StubEngine(engine_cfg.draw_or_resign, result)
    if existing_scores:
        engine.scores.extend(existing_scores)
    li = _RecordingLichess()
    engine.play_move(board if board is not None else chess.Board(),
                     game,
                     cast(Any, li),
                     Timer(),
                     datetime.timedelta(milliseconds=0),
                     False,
                     False,
                     datetime.timedelta(0),
                     engine_cfg,
                     datetime.timedelta(0))
    if li.resigns:
        assert not li.moves
        assert len(li.resigns) == 1
        return result, li
    assert len(li.moves) == 1
    return li.moves[0][1], li


def test_play_move_accepts_pending_draw_offer_from_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """play_move applies the accept path to a search result when an offer is pending."""
    result, _li = _play_stub_move(monkeypatch, _game(), _result(score_cp=-250))
    assert result.draw_offered
    assert not result.resigned


def test_play_move_does_not_offer_draw_without_pending_offer(monkeypatch: pytest.MonkeyPatch) -> None:
    """play_move never turns an unoffered position into a proactive draw offer."""
    result, _li = _play_stub_move(monkeypatch, _game(draw_pending=False), _result(score_cp=-250))
    assert not result.draw_offered


def test_play_move_accepts_pending_draw_instead_of_resigning(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pending offer in a resign-worthy position makes a move instead of resigning."""
    losing_score = chess.engine.PovScore(chess.engine.Cp(-1200), chess.WHITE)
    board = chess.Board()
    board.push_uci("e2e4")
    board.push_uci("e7e5")
    result, li = _play_stub_move(monkeypatch,
                                 _game(),
                                 _result(score_cp=-1200, move_uci="g1f3"),
                                 board=board,
                                 existing_scores=[losing_score, losing_score, losing_score],
                                 draw_or_resign_overrides={"resign_enabled": True,
                                                           "resign_score": -1000,
                                                           "resign_moves": 3})
    assert result.draw_offered
    assert not result.resigned
    assert len(li.moves) == 1
    assert not li.resigns
