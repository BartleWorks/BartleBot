"""The minigame's tables agree with each other and with the game's shape."""

from collections import Counter

from bartlebot.nodes.minigames import bloop_game
from bartlebot.nodes.minigames.bloop_game import Move


def test_each_regular_move_beats_two_of_sineks_six_tokens():
    assert Counter(bloop_game.SINEK_TOKENS.values()) == {Move.SWIPE: 2, Move.HEADBUTT: 2, Move.COUNTER: 2}


def test_bloops_timeline_shows_every_move_once():
    assert sorted(bloop_game.BLOOP_TOKENS.values(), key=lambda m: m.value) == sorted(Move, key=lambda m: m.value)


def test_every_regular_move_has_a_coin_and_every_move_a_generator():
    assert set(bloop_game.COINS.values()) == {Move.SWIPE, Move.HEADBUTT, Move.COUNTER}
    assert set(bloop_game.GENERATOR_PLACES) == set(Move)


def test_both_timelines_have_five_slots():
    assert len(bloop_game.SINEK_SLOT_X) == len(bloop_game.BLOOP_SLOT_X) == bloop_game.TIMELINE_LENGTH


def test_a_walk_takes_its_distance_at_walking_speed():
    assert bloop_game.walk_seconds((0, 0), (0, 0)) == 0.0
    seconds = bloop_game.walk_seconds((0, 0), (407, 0))
    assert seconds == bloop_game.WALK_START_SECONDS + 1.0


def test_the_ultimate_takes_longer_to_make():
    assert bloop_game.make_seconds(Move.ULTIMATE) > 10 * bloop_game.make_seconds(Move.SWIPE)
