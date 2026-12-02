"""Unit tests for skipping a ride: everyone at once, or one player in first."""

from unittest.mock import AsyncMock, patch

import pytest
from wizwalker import Keycode

import bartlebot.nodes.zone_entry.ride_skip as ride_skip
from tests.conftest import FakeClient, FakeMachine

_FLIGHT, _TO = "World/Flight", "World/Island"


class _Passenger(FakeClient):
    """A player on a ride. X starts a loading screen, which ends in _TO after a few reads.

    Every X, and every finished load, is written to the log the whole party shares.
    """

    def __init__(self, number: int, log: list, *, landed=False, deaf=False):
        super().__init__()
        self.number, self.log, self.deaf = number, log, deaf
        self.where = _TO if landed else _FLIGHT
        self.loads_left = 0
        self.zone_name = AsyncMock(side_effect=lambda: self.where)
        self.is_in_npc_range = AsyncMock(side_effect=lambda: self.where == _FLIGHT and not self.loads_left)
        self.is_loading = AsyncMock(side_effect=self._loading)
        self.send_key.side_effect = self._key  # still guarded (tests/press_guard.py)

    def _key(self, key, delay) -> None:
        if key == Keycode.X:
            self.log.append(("press", self.number))
            if not self.deaf:
                self.loads_left = 3

    def _loading(self) -> bool:
        if not self.loads_left:
            return False
        self.loads_left -= 1
        if not self.loads_left:
            self.where = _TO
            self.log.append(("loaded", self.number))
        return True


@pytest.fixture(autouse=True)
def _no_waiting():
    with patch.object(ride_skip, "POLL_INTERVAL", 0):
        yield


def _riders(*passengers: _Passenger) -> list:
    return [(p.number, p) for p in passengers]


async def test_one_player_loads_in_before_the_rest_skip_together():
    log: list = []
    party = [_Passenger(n, log) for n in (1, 2, 3, 4)]

    await ride_skip.skip_one_first(FakeMachine(), _riders(*party), _TO, 0)

    assert log[:2] == [("press", 1), ("loaded", 1)]
    # The other three all press before the first of them has loaded.
    assert sorted(log[2:5]) == [("press", 2), ("press", 3), ("press", 4)]


async def test_skipping_together_waits_for_nobody():
    log: list = []
    party = [_Passenger(n, log) for n in (1, 2)]

    await ride_skip.skip_together(FakeMachine(), _riders(*party), _TO, 0)

    assert sorted(log[:2]) == [("press", 1), ("press", 2)]


async def test_with_a_player_already_loaded_in_the_rest_skip_together():
    log: list = []
    party = [_Passenger(1, log, landed=True), _Passenger(2, log), _Passenger(3, log)]

    await ride_skip.skip_one_first(FakeMachine(), _riders(*party), _TO, 0)

    assert sorted(log[:2]) == [("press", 2), ("press", 3)]


async def test_a_first_player_that_never_leaves_does_not_strand_the_rest():
    log: list = []
    stuck, other = _Passenger(1, log, deaf=True), _Passenger(2, log)

    with patch.object(ride_skip, "RIDE_TIMEOUT", 0.05):
        await ride_skip.skip_one_first(FakeMachine(), _riders(stuck, other), _TO, 0)

    assert ("press", 2) in log


@pytest.mark.parametrize(
    ("ride_zone", "one_first"),
    [
        ("Marleybone/MB_Station/MB_FlightToIronworks", True),
        ("Marleybone/MB_Station/MB_FlightToHydePark", False),
        ("Marleybone/MB_Station/MB_FlightFromCourt", False),
        (_FLIGHT, False),
    ],
)
async def test_only_a_ride_into_an_instance_lands_one_player_first(ride_zone, one_first):
    log: list = []
    party = [_Passenger(n, log) for n in (1, 2, 3)]

    await ride_skip.skip(FakeMachine(), _riders(*party), ride_zone, _TO, 0)

    if one_first:
        assert log[:2] == [("press", 1), ("loaded", 1)]
    else:
        assert sorted(log[:3]) == [("press", 1), ("press", 2), ("press", 3)]
