"""Tests for the matchmaking module."""
from unittest.mock import Mock
from lib.matchmaking import MIN_BOT_CHALLENGE_SECONDS, Matchmaking, estimated_game_duration, game_category
from lib.config import Configuration
from lib.lichess_types import CONFIG_DICT_TYPE, UserProfileType


def make_matchmaking(matchmaking_cfg: CONFIG_DICT_TYPE) -> tuple[Matchmaking, Mock]:
    """Build a Matchmaking instance with a mocked Lichess client for use in tests."""
    mock_li = Mock()
    base_cfg = {"allow_matchmaking": False, "block_list": [], "online_block_list": [], "challenge_timeout": 30}
    config = Configuration({"challenge": {"variants": ["standard"]}, "matchmaking": {**base_cfg, **matchmaking_cfg}})
    user_profile: UserProfileType = {"id": "testbot", "username": "testbot", "perfs": {}}
    return Matchmaking(mock_li, config, user_profile), mock_li


def test_estimated_game_duration() -> None:
    """Test that estimated_game_duration matches Lichess's formula (limit + 40 * increment)."""
    assert estimated_game_duration(60, 1) == 100
    assert estimated_game_duration(0, 0) == 0
    assert estimated_game_duration(600, 5) == 800


def test_game_category_ultra_bullet() -> None:
    """A clock whose estimated duration is below the minimum must be classified as ultraBullet."""
    assert game_category("standard", 0, 0, 0) == "ultraBullet"
    assert game_category("standard", 15, 0, 0) == "ultraBullet"
    assert game_category("standard", MIN_BOT_CHALLENGE_SECONDS - 1, 0, 0) == "ultraBullet"


def test_game_category_bullet() -> None:
    """Test bullet classification just above the ultraBullet boundary and with config values."""
    assert game_category("standard", MIN_BOT_CHALLENGE_SECONDS, 0, 0) == "bullet"
    assert game_category("standard", 60, 1, 0) == "bullet"


def test_game_category_blitz_rapid_classical() -> None:
    """Test blitz, rapid, and classical classification."""
    assert game_category("standard", 180, 1, 0) == "blitz"
    assert game_category("standard", 600, 5, 0) == "rapid"
    assert game_category("standard", 1800, 20, 0) == "classical"


def test_game_category_correspondence_and_variant() -> None:
    """Correspondence and non-standard variants should not be affected by the ultraBullet check."""
    assert game_category("standard", 0, 0, 1) == "correspondence"
    assert game_category("standard", 1, 0, 1) == "correspondence"
    assert game_category("horde", 1, 0, 0) == "horde"


def test_avoid_ultra_bullet_clock_leaves_valid_clock_unchanged() -> None:
    """A clock that is already at or above the minimum should be returned as-is."""
    matchmaking, _mock_li = make_matchmaking({"challenge_initial_time": [60], "challenge_increment": [1]})
    match_config = Configuration({"challenge_initial_time": [60], "challenge_increment": [1]})

    base_time, increment, clock_is_valid = matchmaking.avoid_ultra_bullet_clock(match_config, 60, 1)

    assert (base_time, increment, clock_is_valid) == (60, 1, True)


def test_avoid_ultra_bullet_clock_rerolls_to_a_valid_combination() -> None:
    """An ultraBullet clock should be re-rolled using the configured lists until a valid pairing is found."""
    matchmaking, _mock_li = make_matchmaking({"challenge_initial_time": [60], "challenge_increment": [1]})
    match_config = Configuration({"challenge_initial_time": [60], "challenge_increment": [1]})

    base_time, increment, clock_is_valid = matchmaking.avoid_ultra_bullet_clock(match_config, 0, 0)

    assert clock_is_valid
    assert estimated_game_duration(base_time, increment) >= MIN_BOT_CHALLENGE_SECONDS
    assert (base_time, increment) == (60, 1)


def test_avoid_ultra_bullet_clock_gives_up_when_no_valid_combination_exists() -> None:
    """When every configured combination is ultraBullet, the clock should be reported as invalid."""
    matchmaking, _mock_li = make_matchmaking({"challenge_initial_time": [5], "challenge_increment": [0]})
    match_config = Configuration({"challenge_initial_time": [5], "challenge_increment": [0]})

    base_time, increment, clock_is_valid = matchmaking.avoid_ultra_bullet_clock(match_config, 5, 0)

    assert not clock_is_valid
    assert (base_time, increment) == (5, 0)


def test_choose_opponent_skips_matchmaking_when_only_ultra_bullet_is_configured() -> None:
    """choose_opponent must not try to challenge with a clock Lichess will reject as ultraBullet."""
    matchmaking, mock_li = make_matchmaking({
        "challenge_initial_time": [5],
        "challenge_increment": [0],
        "challenge_days": [None],
        "challenge_variant": "standard",
        "challenge_mode": "casual",
        "overrides": {},
    })

    bot_username, _base_time, _increment, num_days, variant, mode = matchmaking.choose_opponent()

    assert bot_username is None
    assert num_days == 0
    assert variant == "standard"
    assert mode == "casual"
    mock_li.get_online_bots.assert_not_called()
