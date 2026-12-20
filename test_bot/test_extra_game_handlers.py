"""Tests for the user-overridable extra game handlers."""
from __future__ import annotations

import datetime as dt
from typing import Optional
from lib import model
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
