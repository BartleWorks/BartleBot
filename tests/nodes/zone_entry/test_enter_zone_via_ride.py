"""Unit tests for the enter_zone_via_ride node."""

from unittest.mock import AsyncMock, patch

import pytest
from bartleby.runtime.movement.walk import WalkEnd
from wizwalker import XYZ, Keycode

import bartlebot.nodes.zone_entry.enter_zone_via_ride as ride
from tests.conftest import FakeClient, FakeMachine, moves

_FROM, _RIDE, _TO = "World/Dock", "World/Flight", "World/Island"
_BOARD = {"x": 0.0, "y": 0.0, "z": 0.0}
_RESET = {"x": 1.0, "y": 0.0, "z": 0.0}
_NEVER = 10**9


class _Rider(FakeClient):
    """A player the ride moves.

    On the ground it walks about; at Board XYZ the prompt shows (or, boarded by walking,
    the gate loads the ride zone). X on the prompt boards it, and X on the ride's skip prompt
    sends it to _TO. Every zone change is two loading-screen reads, during which the old zone
    is still reported.
    """

    def __init__(
        self,
        *,
        board="object",
        ride_zone=_RIDE,
        zone=_FROM,
        stage="ground",
        skip_prompt_after=0,
        ride_ends_after=None,
        gate_misses=0,
    ):
        super().__init__()
        self.board, self.ride_zone, self.where, self.stage = board, ride_zone, zone, stage
        self.skip_prompt_after = skip_prompt_after  # prompt reads on the ride before the skip prompt shows
        self.ride_ends_after = ride_ends_after  # loading reads on the ride before it ends on its own
        self.gate_misses = gate_misses  # walks into the gate that do not fire it
        self.stands_off = 0.0  # how far off its goal a walk leaves the player (an object's edge)
        self.at = None
        self.boat_moves = True  # an in-zone ride carries the player off the dock once boarded
        self.loads_left, self.pending = 0, None
        self.body.position = AsyncMock(side_effect=lambda: XYZ(self.at or 0.0, 0.0, 0.0))
        self.zone_name = AsyncMock(side_effect=lambda: self.where)
        self.walk_to = AsyncMock(side_effect=self._walk)
        self.is_in_npc_range = AsyncMock(side_effect=self._prompt)
        self.send_key.side_effect = self._key  # still guarded (tests/press_guard.py)
        self.is_loading = AsyncMock(side_effect=self._loading)

    def _load(self, zone: str) -> None:
        self.loads_left, self.pending = 2, zone

    async def _walk(self, xyz) -> None:
        assert self.stage == "ground", "a player on the ride was walked"
        self.at = xyz.x + self.stands_off
        if self.board == "walk" and xyz.x == _BOARD["x"]:
            if self.gate_misses:
                self.gate_misses -= 1
                return
            self.stage = "riding"
            self._load(self.ride_zone)

    async def _prompt(self) -> bool:
        if self.loads_left:
            return False
        if self.stage == "ground":
            return self.board == "object" and self.at == _BOARD["x"] + self.stands_off
        if self.stage == "riding":
            if self.skip_prompt_after > 0:
                self.skip_prompt_after -= 1
                return False
            return True
        return False

    async def _key(self, key, delay) -> None:
        if key != Keycode.X or not await self._prompt():
            return
        if self.stage == "ground":
            if not self.ride_zone and not self.boat_moves:
                return
            self.stage = "riding"
            if self.ride_zone:
                self._load(self.ride_zone)
            else:
                self.at = 5000.0  # the boat pulls away from the dock
        else:
            self.stage = "gone"
            self._load(_TO)

    async def _loading(self) -> bool:
        if self.loads_left:
            self.loads_left -= 1
            if not self.loads_left:
                self.where = self.pending
            return True
        if self.stage == "riding" and self.ride_ends_after is not None:
            self.ride_ends_after -= 1
            if self.ride_ends_after <= 0:
                self.stage = "gone"
                self._load(_TO)
        return False

    @property
    def presses(self) -> int:
        return sum(1 for call in self.send_key.call_args_list if call.args[0] == Keycode.X)


def _params(**extra) -> dict:
    return {"from_zone": _FROM, "to_zone": _TO, "board_xyz": _BOARD, "reset_xyz": _RESET, "ride_zone": _RIDE, **extra}


async def _run(clients, params) -> str:
    with patch.object(ride, "POLL_INTERVAL", 0):
        return await ride.run(FakeMachine(), clients, params)


async def test_the_dragon_is_boarded_by_interacting_then_skipped():
    riders = [_Rider(), _Rider()]

    assert await _run(riders, _params()) == "SUCCESS"

    for rider in riders:
        assert rider.where == _TO
        assert rider.presses == 2  # one to board, one to skip
        assert [call.args[0].x for call in rider.walk_to.call_args_list] == [_BOARD["x"]]


async def test_a_zone_unreadable_at_first_is_waited_for_not_failed():
    """Just off a loading screen the zone reads None for a moment (#282)."""
    rider = _Rider()
    where = rider.zone_name.side_effect
    rider.zone_name = AsyncMock(side_effect=lambda: None if rider.zone_name.await_count <= 1 else where())

    assert await _run([rider], _params()) == "SUCCESS"

    assert rider.where == _TO


async def test_an_airship_is_boarded_through_its_gate():
    rider = _Rider(board="walk")

    assert await _run([rider], _params(board="walk")) == "SUCCESS"

    assert rider.where == _TO
    assert rider.presses == 1  # only the skip


async def test_a_gate_that_does_not_fire_is_retried_from_the_reset():
    rider = _Rider(board="walk", gate_misses=1)

    assert await _run([rider], _params(board="walk")) == "SUCCESS"

    assert [call.args[0].x for call in rider.walk_to.call_args_list] == [_BOARD["x"], _RESET["x"], _BOARD["x"]]


async def test_a_boat_rides_inside_its_zone_and_the_late_skip_prompt_is_pressed_once():
    """Nothing loads on boarding; X must not land again until the skip prompt comes back up."""
    rider = _Rider(ride_zone="", skip_prompt_after=5)

    assert await _run([rider], _params(ride_zone="")) == "SUCCESS"

    assert rider.where == _TO
    assert rider.presses == 2


async def test_an_x_that_leaves_the_player_on_the_dock_is_not_boarding():
    """No loading screen and no movement: the press did nothing, so it is retried from the reset."""
    rider = _Rider(ride_zone="")
    rider.boat_moves = False

    assert await _run([rider], _params(ride_zone="")) == "FAILURE"

    assert [call.args[0].x for call in rider.walk_to.call_args_list] == [
        _BOARD["x"],
        *[_RESET["x"], _BOARD["x"]] * (ride.MAX_RETRIES - 1),
    ]


async def test_a_player_already_on_the_ride_just_skips_it():
    rider = _Rider(zone=_RIDE, stage="riding")

    assert await _run([rider], _params()) == "SUCCESS"

    assert moves(rider) == []
    assert rider.presses == 1


async def test_a_ride_nobody_skips_still_arrives_when_it_ends():
    rider = _Rider(skip_prompt_after=_NEVER, ride_ends_after=20)

    assert await _run([rider], _params()) == "SUCCESS"

    assert rider.where == _TO
    assert rider.presses == 1  # boarding only


async def test_no_prompt_at_the_boarding_point_fails_after_its_retries():
    rider = _Rider()
    rider.is_in_npc_range = AsyncMock(return_value=False)

    assert await _run([rider], _params()) == "FAILURE"

    rider.send_key.assert_not_called()
    # Board, then reset and board again for each retry.
    assert rider.walk_to.call_count == 1 + 2 * (ride.MAX_RETRIES - 1)


async def test_a_player_that_cannot_board_is_left_to_the_arrival_check():
    boarded, stuck = _Rider(), _Rider()
    stuck.is_in_npc_range = AsyncMock(return_value=False)

    with patch(
        "bartlebot.nodes.node_helpers.wait_for_zone_with_recovery", new=AsyncMock(return_value=None)
    ) as recovery:
        assert await _run([boarded, stuck], _params()) == "SUCCESS"

    recovery.assert_awaited_once()
    assert boarded.where == _TO


async def test_a_player_somewhere_else_fails_before_moving():
    rider = _Rider(zone="World/Elsewhere")

    assert await _run([rider], _params()) == "FAILURE"

    assert moves(rider) == []


async def test_a_gate_ride_without_its_ride_zone_is_refused():
    rider = _Rider(board="walk")

    assert await _run([rider], _params(board="walk", ride_zone="")) == "FAILURE"

    assert moves(rider) == []


async def test_nothing_teleports_on_the_way_aboard():
    rider = _Rider()

    assert await _run([rider], _params()) == "SUCCESS"

    rider.teleport.assert_not_called()


async def test_a_walk_that_fails_ends_that_players_boarding_without_a_retry():
    """A wall the walk met is still there: the player is left to the arrival check."""
    rider = _Rider()
    rider.walk_to = AsyncMock(return_value=WalkEnd.NO_ROUTE)

    assert await _run([rider], _params()) == "FAILURE"

    assert [call.args[0].x for call in rider.walk_to.call_args_list] == [_BOARD["x"]]
    assert rider.presses == 0


async def test_a_player_standing_off_board_xyz_is_not_aboard_until_the_boat_moves_it():
    """A walk to a point inside the boat stands at its edge: 200 off Board XYZ is not a ride."""
    rider = _Rider(ride_zone="")
    rider.stands_off = 200.0
    rider.boat_moves = False

    assert await _run([rider], _params(ride_zone="")) == "FAILURE"

    # Never counted aboard, so every try walked to Board XYZ again.
    assert [call.args[0].x for call in rider.walk_to.call_args_list].count(_BOARD["x"]) == ride.MAX_RETRIES


@pytest.mark.parametrize(
    ("flight", "one_first"),
    [
        ("Marleybone/MB_Station/MB_FlightToIronworks", True),
        ("Marleybone/MB_Station/MB_FlightToCourt", False),
        ("Marleybone/MB_Station/MB_FlightFromHydePark", False),
    ],
)
async def test_only_a_flight_into_an_instance_lands_one_player_before_the_rest_skip(flight, one_first):
    riders = [_Rider(board="walk", ride_zone=flight) for _ in range(3)]
    landed_at_press: list[bool] = []

    def _watch(rider):
        press = rider.send_key.side_effect

        async def _key(key, delay):
            if rider is not riders[0]:
                landed_at_press.append(riders[0].where == _TO)
            await press(key, delay)

        rider.send_key.side_effect = _key

    for rider in riders:
        _watch(rider)

    assert await _run(riders, _params(board="walk", ride_zone=flight)) == "SUCCESS"

    assert landed_at_press == [one_first, one_first]
