"""Tests for the user-overridable extra game handlers."""
from __future__ import annotations

import datetime as dt
from typing import Optional
from unittest.mock import Mock

import chess.engine
import pytest

from lib import engine_wrapper, model
from lib.config import Configuration
from lib.lichess_types import GameEventType
from extra_game_handlers import game_specific_options


def make_game(opponent_title: Optional[str]) -> model.Game:
    """Build a `model.Game` where "me" is black and the opponent is white with the given title."""
    game: GameEventType = {"id": "zzzzzzzz", "variant": {"key": "standard", "name": "Standard", "short": "Std"},
                           "speed": "bullet", "perf": {"name": "Bullet"}, "rated": False, "createdAt": 1700000000000,
                           "white": {"id": "c", "name": "c", "title": opponent_title, "rating": 2000},
                           "black": {"id": "b", "name": "b", "title": None, "rating": 3000},
                           "initialFen": "startpos", "clock": {"initial": 90000, "increment": 1000}, "type": "gameFull",
                           "state": {"type": "gameState", "moves": "", "wtime": 90000, "btime": 90000, "winc": 1000,
                                     "binc": 1000, "status": "started"}}
    return model.Game(game, "b", "https://lichess.org/", dt.timedelta(seconds=30))


def test_game_specific_options_bot_opponent() -> None:
    """A bot opponent gets the sharp-line pass switched off and no Sharp Margin key."""
    game = make_game("BOT")
    assert game.opponent.is_bot is True
    assert game_specific_options(game) == {"UseSharp": False}


def test_game_specific_options_human_opponent() -> None:
    """A human opponent keeps today's Sharp Margin override and no UseSharp key."""
    game = make_game(None)
    assert game.opponent.is_bot is False
    assert game_specific_options(game) == {"Sharp Margin": 30}


@pytest.mark.parametrize(("title", "advertised", "expected"), [
    ("BOT", ["UseSharp"], {"UseSharp": False}),
    (None, ["Sharp Margin"], {"Sharp Margin": 30}),
    ("BOT", [], {}),
    (None, [], {}),
])
def test_configure_only_sends_advertised_sharp_options(
        title: Optional[str], advertised: list[str], expected: dict[str, int | bool]) -> None:
    """Game-specific sharp options must not break engines without those options."""
    engine = Mock(spec=chess.engine.SimpleEngine)
    engine.options = chess.engine.UciOptionMap()
    for name in advertised:
        engine.options[name] = Mock()

    def configure(options: dict[str, object]) -> None:
        for name in options:
            if name not in engine.options:
                raise chess.engine.EngineError(f"unsupported option: {name}")

    engine.configure.side_effect = configure
    wrapper = engine_wrapper.EngineWrapper({}, Configuration({}))
    wrapper.engine = engine
    wrapper.configure({}, make_game(title))
    engine.configure.assert_called_once_with(expected)
