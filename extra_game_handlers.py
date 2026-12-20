"""Functions for the user to implement when the config file is not adequate to express bot requirements."""
from lib import model
from lib.lichess_types import OPTIONS_TYPE


def game_specific_options(game: model.Game) -> OPTIONS_TYPE:
    """
    Return a dictionary of engine options based on game aspects.

    By default, an empty dict is returned so that the options in the configuration file are used.
    """
    # Bot opponents get the sharp-line pass switched off outright (requires engine v1.9.2+ for the
    # "UseSharp" option); with the pass off, a margin override is meaningless, so it is omitted rather
    # than sent as dead config. Human opponents keep today's margin override and leave UseSharp alone
    # so the engine's own default (true) applies.
    if game.opponent.is_bot:
        return {"UseSharp": False}
    return {"Sharp Margin": 30}


def is_supported_extra(challenge: model.Challenge) -> bool:  # noqa: ARG001
    """
    Determine whether to accept a challenge.

    By default, True is always returned so that there are no extra restrictions beyond those in the config file.
    """
    return True
