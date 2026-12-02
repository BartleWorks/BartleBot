"""walk_clients: every client walked at once on core's route walker, on simulated clients.

The rest of the suite walks on ``walk_double`` (``tests/conftest.py``); these put the real
walk back and walk core's ``SimClient`` on planners built here, as core's own walker tests do.
"""

import asyncio
import logging
import time
from unittest.mock import AsyncMock

import pytest
from bartleby.runtime.arbiter import Owner
from bartleby.runtime.movement.collision import MESH, WALKABLE, Solid
from bartleby.runtime.movement.route import ZoneFiles, build_planner
from bartleby.runtime.movement.walk import WalkEnd, WalkResult
from bartleby.runtime.testing.sim_client import SimClient
from wizwalker import XYZ

from bartlebot.nodes import walking
from bartlebot.options import bot_options
from tests.conftest import FakeClient, FakeMachine

ZONE = "Test/T_Walk"
_IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def _floor(x0, y0, x1, y1, z=0.0):
    a, b, c, d = (x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)
    return [a, b, c, a, c, d]


def _planner():
    """A hall, and an island no floor joins to it."""
    vertices = [*_floor(0, 0, 4000, 2000), *_floor(6000, 0, 7000, 1000)]
    faces = [(k, k + 1, k + 2) for k in range(0, len(vertices), 3)]
    solid = Solid(MESH, WALKABLE, _IDENTITY, (0.0, 0.0, 0.0), 1.0, (), vertices, faces)
    return build_planner(ZoneFiles(ZONE, [solid], [], {}))


def split_hall():
    """Two halls, x 0 to 600 and x 1000 to 2000, each y 0 to 3000, joined only by a corridor
    along their foot (y 0 to 300): a point across the gap is a long way around."""
    vertices = [*_floor(0, 0, 600, 3000), *_floor(600, 0, 1000, 300), *_floor(1000, 0, 2000, 3000)]
    faces = [(k, k + 1, k + 2) for k in range(0, len(vertices), 3)]
    solid = Solid(MESH, WALKABLE, _IDENTITY, (0.0, 0.0, 0.0), 1.0, (), vertices, faces)
    return build_planner(ZoneFiles(ZONE, [solid], [], {}))


@pytest.fixture
def real_walks(monkeypatch):
    """The real walk, on this file's zone. Planners are built once: each walk gets a copy."""
    monkeypatch.setattr(walking, "walk_one", walking._walk_one)
    monkeypatch.setattr(walking, "has_map", lambda zone: zone == ZONE)
    built = _planner()

    async def _load(zone):
        import dataclasses  # noqa: PLC0415

        return dataclasses.replace(
            built, passable=built.passable.copy(), links=list(built.links), closed=[], blocks=[], _took={}
        )

    monkeypatch.setattr(walking, "load_planner", _load)
    monkeypatch.setattr(walking, "FIGHT_PREEMPT_WAIT", 0.05)


def _client(at=(200.0, 1000.0, 0.0)) -> SimClient:
    # A mount's +100%, so a walk goes 1,200 units a second; the walk never writes it.
    sim = SimClient(position=at, zone=ZONE, speed=100)
    sim.teleport = AsyncMock()
    return sim


def _machine(**options) -> FakeMachine:
    return FakeMachine(options={walking.AVOID_MOBS: True, **options})


async def test_every_client_walks_at_once_each_from_where_it_stands(real_walks):
    a, b = _client((200.0, 500.0, 0.0)), _client((200.0, 1500.0, 0.0))
    started = time.monotonic()

    walked = await walking.walk_clients(_machine(), [a, b], (1400.0, 1000.0, 0.0))

    assert [w.result.end for w in walked] == [WalkEnd.ARRIVED, WalkEnd.ARRIVED]
    assert all(w.ok for w in walked)
    # Each walks about 1,300 units at 1,200 a second: together, not one after the other.
    assert time.monotonic() - started < 2.0
    assert walked[0].result.start[1] == pytest.approx(500.0)
    assert walked[1].result.start[1] == pytest.approx(1500.0)
    a.teleport.assert_not_awaited()
    b.teleport.assert_not_awaited()


async def test_no_route_fails_with_the_zone_and_both_points_and_never_teleports(real_walks):
    client = _client()
    machine = _machine()

    walked = await walking.walk_clients(machine, [client], (6500.0, 500.0, 0.0), numbers=[3])

    assert walked[0].result.end is WalkEnd.NO_ROUTE
    assert not walked[0].ok
    client.teleport.assert_not_awaited()
    assert client.position == (200.0, 1000.0, 0.0)
    message = next(m for m, _ in machine.logs if m.startswith("P3:"))
    assert ZONE in message and "(200, 1000)" in message and "(6500, 500)" in message


async def test_a_zone_with_no_map_is_no_route_and_nothing_walks(real_walks):
    client = _client()
    client.zone = "Test/T_Unmapped"

    walked = await walking.walk_clients(_machine(), [client], (1400.0, 1000.0, 0.0))

    assert walked[0].result.end is WalkEnd.NO_ROUTE
    assert "no walking map" in walked[0].result.detail
    assert client.inputs == []


async def _take_while_walking(machine, client, owner: Owner, *, hold_for: float = 0.05) -> None:
    """Once *client*'s walk holds it, take it as *owner* from another task for *hold_for* seconds."""
    while (lease := machine.arbiter.holder(client)) is None or lease.owner is not Owner.MOVEMENT:
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.1)  # under way, not still planning
    async with machine.arbiter.acquire(client, owner, detail="taking"):
        await asyncio.sleep(hold_for)


async def test_a_walk_taken_for_a_dialogue_press_walks_on_once_it_is_let_go(real_walks):
    """The run's dialogue watcher leases HOTKEY, above a walk's MOVEMENT (Stage 4 of #301)."""
    client = _client()
    machine = _machine()

    walking_task = asyncio.create_task(walking.walk_clients(machine, [client], (1400.0, 1000.0, 0.0)))
    await _take_while_walking(machine, client, Owner.HOTKEY)
    (walked,) = await asyncio.wait_for(walking_task, 5.0)

    assert walked.ok
    assert walked.result.end is WalkEnd.ARRIVED
    assert any("walk paused for hotkey" in m for m, _ in machine.logs)


async def test_a_walk_a_resize_takes_walks_on_too(real_walks):
    client = _client()
    machine = _machine()

    walking_task = asyncio.create_task(walking.walk_clients(machine, [client], (1400.0, 1000.0, 0.0)))
    await _take_while_walking(machine, client, Owner.DISPLAY)
    (walked,) = await asyncio.wait_for(walking_task, 5.0)

    assert walked.ok


@pytest.mark.parametrize("owner", [Owner.COMBAT, Owner.RECOVERY])
async def test_a_walk_a_fight_or_a_relog_takes_is_over(real_walks, owner):
    client = _client()
    machine = _machine()

    walking_task = asyncio.create_task(walking.walk_clients(machine, [client], (3800.0, 1000.0, 0.0)))
    await _take_while_walking(machine, client, owner)
    (walked,) = await asyncio.wait_for(walking_task, 5.0)

    assert not walked.ok
    assert walked.result.end is WalkEnd.BLOCKED
    assert "its movement was taken" in walked.result.detail


async def test_a_zone_change_on_the_way_is_reported_and_is_not_arriving(real_walks):
    client = _client()

    async def _door():
        while client.position[0] < 600:
            await asyncio.sleep(0.01)
        client.zone = "Test/T_Other"

    door = asyncio.create_task(_door())
    walked = await walking.walk_clients(_machine(), [client], (3000.0, 1000.0, 0.0))
    await door

    assert walked[0].result.end is WalkEnd.ZONE_CHANGED
    assert not walked[0].ok


async def test_a_walk_into_an_exit_has_done_its_part_standing_there_or_once_moved():
    standing = walking.Walked(WalkResult(WalkEnd.ARRIVED, ZONE, (0, 0, 0), (1, 1, 0)), into_exit=True)
    moved = walking.Walked(WalkResult(WalkEnd.ZONE_CHANGED, ZONE, (0, 0, 0), (1, 1, 0)), into_exit=True)
    elsewhere = walking.Walked(WalkResult(WalkEnd.ZONE_CHANGED, ZONE, (0, 0, 0), (1, 1, 0)), into_exit=False)

    assert standing.ok and moved.ok
    assert not elsewhere.ok


async def test_a_fight_on_the_way_waits_for_ambient_combat_to_take_the_node_over(real_walks):
    client = _client()
    machine = _machine()

    async def _ambush():
        while client.position[0] < 600:
            await asyncio.sleep(0.01)
        client.battle = True

    ambush = asyncio.create_task(_ambush())
    node = asyncio.create_task(walking.walk_clients(machine, [client], (3000.0, 1000.0, 0.0)))
    await ambush
    # The watcher's preempt arrives while the node waits: the cancel ends it, with no failure logged.
    await asyncio.sleep(0.01)
    node.cancel()
    with pytest.raises(asyncio.CancelledError):
        await node
    assert not any(m.startswith("FAILURE") for m, _ in machine.logs)
    assert client.held == set()


async def test_a_fight_nothing_takes_over_fails_after_the_wait(real_walks):
    client = _client()
    client.battle = True
    machine = _machine()

    walked = await walking.walk_clients(machine, [client], (3000.0, 1000.0, 0.0))

    assert walked[0].result.end is WalkEnd.FIGHT
    assert any(m.startswith("FAILURE: a fight started on the walk of P1") for m, _ in machine.logs)


async def test_a_walk_writes_no_speed(real_walks):
    assert walking.WALKS_WRITE_SPEED is False
    client = _client()

    await walking.walk_clients(_machine(), [client], (1400.0, 1000.0, 0.0))

    assert [r for r in client.inputs if r.kind == "speed"] == []
    assert client.speed == 100


@pytest.mark.parametrize("avoid", [True, False])
async def test_avoid_mobs_plans_around_patrols_and_watches_mobs_only_when_on(real_walks, monkeypatch, avoid):
    made = []
    real = walking.RouteWalker

    def _walker(*args, **kwargs):
        made.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(walking, "RouteWalker", _walker)

    await walking.walk_clients(_machine(**{walking.AVOID_MOBS: avoid}), [_client()], (1400.0, 1000.0, 0.0))

    assert made[0]["avoid"] is avoid and made[0]["watch_mobs"] is avoid


# --- costing a walk before it is made (Stage 2 of #340) -------------------------------------


async def test_seconds_to_costs_every_goal_for_every_client_at_its_own_speed(real_walks):
    on_foot, mounted = _client((200.0, 1000.0, 0.0)), _client((200.0, 1000.0, 0.0))
    on_foot.speed = 0
    goals = [(1400.0, 1000.0, 0.0), (3200.0, 1000.0, 0.0), (6500.0, 500.0, 0.0)]  # the last on the island

    (foot, mount) = await walking.seconds_to(_machine(), [on_foot, mounted], goals)

    assert foot[0] == pytest.approx(1200 / 600, rel=0.1)
    assert foot[1] == pytest.approx(3000 / 600, rel=0.1)
    assert mount[:2] == pytest.approx([s / 2 for s in foot[:2]])
    assert foot[2] is None and mount[2] is None


async def test_seconds_to_finds_the_long_way_around(monkeypatch):
    import dataclasses  # noqa: PLC0415

    built = split_hall()

    async def _load(_zone):
        return dataclasses.replace(built, passable=built.passable.copy(), closed=[], blocks=[], _took={})

    monkeypatch.setattr(walking, "has_map", lambda zone: zone == ZONE)
    monkeypatch.setattr(walking, "load_planner", _load)
    client = _client((300.0, 1500.0, 0.0))
    client.speed = 0

    ((across, along),) = await walking.seconds_to(_machine(), [client], [(1300.0, 1500.0, 0.0), (300.0, 2900.0, 0.0)])

    assert across > 2500 / 600  # 1,000 units in a straight line, but around by the foot
    assert along == pytest.approx(1400 / 600, rel=0.1)
    assert along < across


async def test_seconds_to_is_none_where_there_is_no_map_or_the_client_is_loading(real_walks):
    elsewhere, loading = _client(), _client()
    elsewhere.zone = "Test/Unmapped"
    loading.loading = True

    assert await walking.seconds_to(_machine(), [elsewhere], [(1400.0, 1000.0, 0.0)]) is None
    assert await walking.seconds_to(_machine(), [loading], [(1400.0, 1000.0, 0.0)]) is None


@pytest.mark.parametrize("avoid", [True, False])
async def test_seconds_to_plans_as_the_walk_would_by_avoid_mobs(real_walks, monkeypatch, avoid):
    from bartleby.runtime.movement.route import ZonePlanner  # noqa: PLC0415

    asked = []
    real = ZonePlanner.seconds_to

    def _seconds_to(self, start, goals, avoid=True, speed=600.0, stop=None):
        asked.append(avoid)
        return real(self, start, goals, avoid, speed, stop)

    monkeypatch.setattr(ZonePlanner, "seconds_to", _seconds_to)

    await walking.seconds_to(_machine(**{walking.AVOID_MOBS: avoid}), [_client()], [(1400.0, 1000.0, 0.0)])

    assert asked == [avoid]


async def test_each_walk_holds_a_movement_lease_on_the_runs_arbiter(real_walks):
    client = _client()
    machine = _machine()
    held = []
    machine.arbiter.subscribe(lambda key, lease: held.append(lease.owner.name if lease else None))

    await walking.walk_clients(machine, [client], (1400.0, 1000.0, 0.0))

    assert held == ["MOVEMENT", None]


def test_avoid_mobs_resolves_through_the_four_levels():
    """The user's override, the bot's declaration, the app setting, then the spec's True."""
    from bartlebot.bot.schema import BotConfig, BotOptionModel, StateModel  # noqa: PLC0415

    def _config(declared=None):
        options = [] if declared is None else [BotOptionModel(name=walking.AVOID_MOBS, type="bool", default=declared)]
        return BotConfig(
            id="b",
            name="B",
            initial="a",
            recovery_state="a",
            states=[StateModel(id="a", node_type="interact", params={})],
            transitions=[],
            options=options,
        )

    def resolve(config, **kw):
        return bot_options.resolve_for_config(config, walking.AVOID_MOBS, **kw).value

    assert bot_options.APP_SETTING_KEYS[walking.AVOID_MOBS] == "default_avoid_mobs"
    assert resolve(_config()) is True
    assert resolve(_config(), app_value=False) is False
    assert resolve(_config(declared=True), app_value=False) is True
    assert resolve(_config(declared=True), app_value=False, override=False) is False


async def test_a_hooked_clients_first_fight_check_and_key_read_are_made_ahead():
    client = _client()
    read = AsyncMock(return_value=False)
    client.in_battle = read

    await walking.warm_lookups(client)

    read.assert_awaited_once()


async def test_warming_a_client_that_cannot_be_read_raises_nothing():
    client = _client()
    client.in_battle = AsyncMock(side_effect=OSError("closed"))

    await walking.warm_lookups(client)


class _GateUnderGoal:
    """A walker whose first walk finds its goal on a closed gate's floor, as core's does for an
    interact point inside the object the client lists."""

    walks: list = []

    def __init__(self, client, planner, **kwargs):
        self.client = client

    async def walk(self, lease, goal, **_kw):
        from bartleby.runtime.movement.gates import Crossing, NoRoute  # noqa: PLC0415

        _GateUnderGoal.walks.append(tuple(goal))
        if len(_GateUnderGoal.walks) == 1:
            crossing = Crossing(before=(1300.0, 1000.0, 0.0), after=self.after(goal), length=40.0)
            why = NoRoute(ZONE, (200.0, 1000.0, 0.0), tuple(goal), gate="Pedestal", crossing=crossing)
            return WalkResult(WalkEnd.NO_ROUTE, ZONE, (200.0, 1000.0, 0.0), tuple(goal), no_route=why)
        return WalkResult(WalkEnd.ARRIVED, ZONE, (200.0, 1000.0, 0.0), tuple(goal), position=tuple(goal))

    @staticmethod
    def after(goal):
        return tuple(goal)


@pytest.fixture
def gate_under_goal(real_walks, monkeypatch):
    _GateUnderGoal.walks = []
    monkeypatch.setattr(walking, "RouteWalker", _GateUnderGoal)
    return _GateUnderGoal


async def test_an_interact_point_inside_its_object_is_walked_to_the_objects_edge(gate_under_goal):
    walked = await walking.walk_clients(_machine(), [_client()], (1340.0, 1000.0, 0.0), approach=True)

    assert walked[0].ok
    assert gate_under_goal.walks == [(1340.0, 1000.0, 0.0), (1300.0, 1000.0, 0.0)]


async def test_a_walk_that_is_no_approach_stops_at_the_gate(gate_under_goal):
    walked = await walking.walk_clients(_machine(), [_client()], (1340.0, 1000.0, 0.0))

    assert walked[0].result.end is WalkEnd.NO_ROUTE
    assert gate_under_goal.walks == [(1340.0, 1000.0, 0.0)]


async def test_a_gate_between_and_not_under_the_point_is_not_walked_up_to(gate_under_goal, monkeypatch):
    monkeypatch.setattr(gate_under_goal, "after", staticmethod(lambda goal: (900.0, 1000.0, 0.0)))

    walked = await walking.walk_clients(_machine(), [_client()], (1340.0, 1000.0, 0.0), approach=True)

    assert walked[0].result.end is WalkEnd.NO_ROUTE
    assert gate_under_goal.walks == [(1340.0, 1000.0, 0.0)]


async def test_each_walk_is_a_span_in_the_run_trace(real_walks, monkeypatch, tmp_path):
    import json  # noqa: PLC0415

    from bartleby.runtime import run_trace  # noqa: PLC0415

    monkeypatch.setenv("BARTLEBOT_DEV", "1")
    client = _client()
    path = run_trace.start(lambda c: 1, tmp_path)
    try:
        await walking.walk_clients(_machine(), [client], (1400.0, 1000.0, 0.0))
    finally:
        run_trace.stop()

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    walk = next(r for r in records if r.get("kind") == "span" and r.get("name") == "walk")
    text = json.dumps(walk)
    for field in ("zone", "end", "distance", "seconds", "stalls", "detours"):
        assert field in text, field
    assert '"arrived"' in text


def test_every_node_that_walks_declares_avoid_mobs():
    """A node whose run reaches a walk offers the option that shapes it (nodes/CLAUDE.md)."""
    import inspect  # noqa: PLC0415

    from bartlebot.nodes.registry import NODE_REGISTRY, NODE_SPECS  # noqa: PLC0415

    walks = (
        "reach_prompt(",
        "reach_sigil_prompt(",
        "clear_stale_prompt(",
        "take_turns(",
        "walk_clients(",
        "walk_all(",
        "fire_trigger(",
        "navigate(",
        "enter_zone.run(",
        "navigate_to_potion_vendor(",
    )
    missing = []
    for node_type, run in NODE_REGISTRY.items():
        source = inspect.getsource(inspect.getmodule(run))
        if any(w in source for w in walks):
            if not any(o.name == walking.AVOID_MOBS for o in NODE_SPECS[node_type].required_bot_options):
                missing.append(node_type)
    assert missing == []


# --- the hop (Stage 7 of #322) -------------------------------------------------------------------

_START = (1000.0, 1000.0, 0.0)
_END = (1250.0, 1000.0, 0.0)  # 250 past the start, inside HOP_SPAN


def _hopper(at=_START, zone="Test/Hop") -> FakeClient:
    """A client standing at *at*, whose position moves to wherever it is teleported."""
    client = FakeClient()
    client.zone_name.return_value = zone
    client.here = XYZ(*at)

    async def position():
        return client.here

    async def teleport(xyz, *args, **kwargs):
        client.here = XYZ(xyz.x, xyz.y, xyz.z)

    client.body.position = AsyncMock(side_effect=position)
    client.teleport = AsyncMock(side_effect=teleport)
    return client


@pytest.fixture
def quick_settle(monkeypatch):
    monkeypatch.setattr(walking, "HOP_SETTLE", 0.05)


def test_hop_max_and_the_start_tolerance_are_pinned():
    """The user's numbers of 2026-11-26. Read from the source too, so a change to either is a
    change to this test, seen in review."""
    import re  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    assert walking.HOP_MAX == 350.0
    assert walking.HOP_START_TOLERANCE == 50.0
    assert walking.HOP_SPAN == 300.0
    source = Path(walking.__file__).read_text(encoding="utf-8")
    assert re.search(r"^HOP_MAX = 350\.0$", source, re.M)


def test_a_chain_of_hops_never_outruns_walking():
    assert walking.HOP_SETTLE == 1.0
    assert walking.HOP_MAX / walking.HOP_SETTLE < walking.WALKING_PACE


async def test_a_hop_lands_with_one_write(quick_settle):
    client, machine = _hopper(), FakeMachine()

    assert await walking.hop(machine, client, "Test/Hop", _START, _END) is True

    client.teleport.assert_awaited_once()
    assert tuple(client.teleport.await_args.args[0]) == _END


async def test_a_hop_reads_back_only_once_it_has_settled(monkeypatch):
    """Right after the write the position reads as the end whether or not the server keeps it.
    The server puts this one back a moment later, and the hop has to see that."""
    monkeypatch.setattr(walking, "HOP_SETTLE", 0.2)
    client, machine = _hopper(), FakeMachine()

    async def teleport(xyz, *args, **kwargs):
        client.here = XYZ(xyz.x, xyz.y, xyz.z)

        async def snap_back():
            await asyncio.sleep(0.05)
            client.here = XYZ(*_START)

        asyncio.get_running_loop().create_task(snap_back())

    client.teleport.side_effect = teleport

    assert await walking.hop(machine, client, "Test/Hop", _START, _END) is False
    client.teleport.assert_awaited_once()  # never written again
    assert any("was undone" in m and lvl == logging.WARNING for m, lvl in machine.logs)


async def test_a_hop_the_server_undoes_fails_and_is_not_retried(quick_settle):
    client, machine = _hopper(), FakeMachine()
    client.teleport.side_effect = None  # the write lands nowhere: the wizard stays put

    assert await walking.hop(machine, client, "Test/Hop", _START, _END) is False
    client.teleport.assert_awaited_once()


@pytest.mark.parametrize(
    ("setup", "why"),
    [
        # Standing far from the end, whatever the start param says.
        (lambda c: setattr(c, "here", XYZ(600.0, 1000.0, 0.0)), "past HOP_MAX"),
        # Near enough to the end, but not at the node's start.
        (lambda c: setattr(c, "here", XYZ(1100.0, 1100.0, 0.0)), "from the start"),
        (lambda c: setattr(c.zone_name, "return_value", "Test/Elsewhere"), "Test/Elsewhere"),
        (lambda c: setattr(c.is_loading, "return_value", True), "loading"),
        (lambda c: setattr(c.in_battle, "return_value", True), "fight"),
    ],
)
async def test_a_hop_that_fails_a_check_writes_nothing(quick_settle, setup, why):
    client, machine = _hopper(), FakeMachine()
    setup(client)

    assert await walking.hop(machine, client, "Test/Hop", _START, _END) is False

    client.teleport.assert_not_awaited()
    assert any(why in m and lvl == logging.WARNING for m, lvl in machine.logs), machine.logs


async def test_a_hop_measures_from_where_the_wizard_stands_not_the_start_param(quick_settle):
    """A start param close to the end cannot stretch a hop from somewhere else."""
    client, machine = _hopper(at=(700.0, 1000.0, 0.0)), FakeMachine()

    assert await walking.hop(machine, client, "Test/Hop", (1240.0, 1000.0, 0.0), _END) is False
    client.teleport.assert_not_awaited()


async def test_a_hop_writes_nothing_while_another_lease_holds_the_client(quick_settle):
    from bartleby.runtime.arbiter import Owner  # noqa: PLC0415

    client, machine = _hopper(), FakeMachine()
    held, release = asyncio.Event(), asyncio.Event()

    async def hold():
        async with machine.arbiter.acquire(client, Owner.COMBAT):
            held.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await held.wait()
    try:
        assert await walking.hop(machine, client, "Test/Hop", _START, _END) is False
    finally:
        release.set()
        await holder
    client.teleport.assert_not_awaited()


async def test_a_hop_whose_lease_is_taken_while_it_settles_fails(monkeypatch):
    from bartleby.runtime.arbiter import Owner  # noqa: PLC0415

    monkeypatch.setattr(walking, "HOP_SETTLE", 5.0)
    client, machine = _hopper(), FakeMachine()
    hop = asyncio.create_task(walking.hop(machine, client, "Test/Hop", _START, _END))
    while not client.teleport.await_count:
        await asyncio.sleep(0)

    async with machine.arbiter.acquire(client, Owner.COMBAT):
        assert await asyncio.wait_for(hop, timeout=2) is False
    assert any("was interrupted" in m for m, _ in machine.logs)
    client.teleport.assert_awaited_once()


async def test_a_failed_write_fails_the_hop_and_is_not_retried(quick_settle):
    client, machine = _hopper(), FakeMachine()
    client.teleport.side_effect = ValueError("Tried to teleport while should update bool is set")

    assert await walking.hop(machine, client, "Test/Hop", _START, _END) is False
    client.teleport.assert_awaited_once()


def _hop_state(start, end):
    from bartlebot.bot.schema import StateModel  # noqa: PLC0415

    def xyz(p):
        return {"x": p[0], "y": p[1], "z": p[2]}

    return StateModel(id="h", node_type="teleport_to_xyz", params={"start_xyz": xyz(start), "end_xyz": xyz(end)})


def test_a_teleport_to_xyz_spanning_past_hop_span_is_an_error():
    assert walking.span_error(_hop_state(_START, (1300.0, 1000.0, 0.0))) is None
    too_far = walking.span_error(_hop_state(_START, (1301.0, 1000.0, 0.0)))
    assert too_far is not None and "301 apart" in too_far
    # In three dimensions, as hop measures.
    assert walking.span_error(_hop_state(_START, (1250.0, 1000.0, 200.0))) is not None


def test_only_a_teleport_to_xyz_with_both_points_has_a_span():
    from bartlebot.bot.schema import StateModel  # noqa: PLC0415

    assert walking.span_error(StateModel(id="w", node_type="walk_to_xyz", params={})) is None
    assert walking.span_error(StateModel(id="h", node_type="teleport_to_xyz", params={"start_xyz": None})) is None


async def test_a_fight_met_on_a_walk_by_hand_waits_for_nothing(monkeypatch):
    """Outside a run nothing preempts a walk, so walk_clients does not wait for one."""

    async def fought(machine, client, number, goal, *args, **kwargs):
        return walking.Walked(WalkResult(WalkEnd.FIGHT, ZONE, (0.0, 0.0, 0.0), tuple(goal)))

    monkeypatch.setattr(walking, "walk_one", fought)
    monkeypatch.setattr(walking, "FIGHT_PREEMPT_WAIT", 5.0)
    machine = _machine()
    started = time.monotonic()

    await walking.walk_clients(machine, [FakeClient()], (1.0, 2.0, 3.0), wait_for_preempt=False)

    assert time.monotonic() - started < 1.0
    assert any("a fight started on the walk" in m for m, _ in machine.logs)


# --- a walk into a fight (Stage 5 of #322) ---------------------------------------------------


def _two_patrols():
    """The hall with two ghosts on patrol: one at x 3000 across y 300 to 700, the fight's, and
    one at x 1500 across y 800 to 1200, on the straight way there."""
    import numpy as np  # noqa: PLC0415
    from bartleby.runtime.movement.patrols import Patrol  # noqa: PLC0415

    vertices = _floor(0, 0, 4000, 2000)
    solid = Solid(MESH, WALKABLE, _IDENTITY, (0.0, 0.0, 0.0), 1.0, (), vertices, [(0, 1, 2), (3, 4, 5)])
    ghosts = [
        Patrol("Ghosts 01", "Ghost", 200, 1, np.array([(3000, 300, 0), (3000, 700, 0)], dtype=float)),
        Patrol("Ghosts 02", "Ghost", 200, 1, np.array([(1500, 800, 0), (1500, 1200, 0)], dtype=float)),
    ]
    return build_planner(ZoneFiles(ZONE, [solid], ghosts, {}))


@pytest.fixture
def two_patrols(real_walks, monkeypatch):
    built = _two_patrols()

    async def _load(zone):
        import dataclasses  # noqa: PLC0415

        return dataclasses.replace(built, passable=built.passable.copy(), closed=[], blocks=[], _took={})

    monkeypatch.setattr(walking, "load_planner", _load)
    return built


FIGHT_MOB, OTHER_MOB = (3000.0, 500.0, 0.0), (1500.0, 1000.0, 0.0)


def _ghosts(client):
    """The two ghosts standing on their paths, and a watch that starts a fight with whichever
    the wizard comes within its trigger radius of, as the server would."""
    from bartleby.runtime.testing.sim_client import SimEntity  # noqa: PLC0415

    fight, other = SimEntity("Ghost", FIGHT_MOB, mob=True), SimEntity("Ghost", OTHER_MOB, mob=True)
    client.entities = [fight, other]
    started: list[tuple[float, float, float]] = []

    async def _trigger():
        while not started:
            for mob in (FIGHT_MOB, OTHER_MOB):
                if ((client.position[0] - mob[0]) ** 2 + (client.position[1] - mob[1]) ** 2) ** 0.5 < 200:
                    started.append(mob)
                    client.battle = True
            await asyncio.sleep(0.01)

    return fight, started, asyncio.create_task(_trigger())


async def test_a_walk_into_a_fight_starts_that_fight_and_ends_there_with_no_wait(two_patrols):
    client = _client()
    fight, started, trigger = _ghosts(client)
    machine = _machine()

    walked = await walking.walk_clients(machine, [client], FIGHT_MOB, fight=True, spare=[fight.gid])
    trigger.cancel()

    assert walked[0].result.end is WalkEnd.FIGHT and walked[0].ok
    assert started == [FIGHT_MOB]
    assert not any("waiting for ambient combat" in m or m.startswith("FAILURE") for m, _ in machine.logs)
    assert client.held == set()


async def test_with_avoid_mobs_on_a_walk_to_anything_else_starts_no_fight(two_patrols):
    client = _client()
    _fight, started, trigger = _ghosts(client)

    walked = await walking.walk_clients(_machine(), [client], (3800.0, 1800.0, 0.0))
    trigger.cancel()

    assert walked[0].result.arrived
    assert started == []


async def test_a_fight_met_during_ambient_combat_waits_for_no_preempt(real_walks, monkeypatch):
    # Far longer than the walk itself takes under -n auto's load, so only a wait could reach it.
    monkeypatch.setattr(walking, "FIGHT_PREEMPT_WAIT", 5.0)
    client = _client()
    client.battle = True
    machine = _machine()
    machine.is_ambient_combat_active = True

    began = time.monotonic()
    walked = await walking.walk_clients(machine, [client], (3000.0, 1000.0, 0.0))

    assert walked[0].result.end is WalkEnd.FIGHT and not walked[0].ok
    assert time.monotonic() - began < walking.FIGHT_PREEMPT_WAIT
    assert any("during ambient combat" in m for m, _ in machine.logs)


def _alive(client, *mobs):
    """The mobs standing at each of *mobs* now, in *client*'s entity list."""
    from bartleby.runtime.testing.sim_client import SimEntity  # noqa: PLC0415

    client.entities = [SimEntity("Ghost", at, mob=True) for at in mobs]


@pytest.mark.parametrize("avoid, clear", [(True, True), (False, False)])
async def test_a_walk_is_clear_of_patrols_only_when_its_planned_route_stays_outside_every_trigger(
    two_patrols, avoid, clear
):
    client = _client(at=(200.0, 1000.0, 0.0))
    _alive(client, FIGHT_MOB, OTHER_MOB)

    # Straight across is through the second ghost's path; avoiding, the plan goes around it.
    assert (
        await walking.passes_clear_of_patrols(_machine(**{walking.AVOID_MOBS: avoid}), client, (2800, 1000, 0)) is clear
    )


@pytest.mark.parametrize("start", [(200.0, 1000.0, 0.0), OTHER_MOB], ids=["before its path", "inside its radius"])
async def test_a_beaten_mobs_patrol_is_no_danger_to_a_walk(two_patrols, start):
    """A boss room after the fight: the spawn files still list the mob the party beat, and the
    party stands in its radius, which refused every wisp in Captain Nemo's Ruined Hermitage."""
    client = _client(at=start)
    _alive(client, FIGHT_MOB)  # the second ghost was beaten; only the first walks its path

    machine = _machine(**{walking.AVOID_MOBS: False})
    assert await walking.passes_clear_of_patrols(machine, client, (2800, 1000, 0))


async def test_with_no_mob_loaded_a_walk_is_clear_of_patrols_without_planning(two_patrols, monkeypatch):
    client = _client(at=OTHER_MOB)
    plan = AsyncMock()
    monkeypatch.setattr(walking, "plan_in_thread", plan)

    assert await walking.passes_clear_of_patrols(_machine(**{walking.AVOID_MOBS: False}), client, (2800, 1000, 0))
    plan.assert_not_awaited()


def test_a_patrol_is_live_only_with_a_mob_near_its_path(two_patrols):
    fight, other = two_patrols.patrols
    on_path = (3000.0 + walking.LIVE_PATROL_REACH - 1, 650.0, 0.0)  # mid-step, just off it
    off_path = (3000.0 + walking.LIVE_PATROL_REACH + 1, 500.0, 0.0)

    assert walking.live_patrols(two_patrols.patrols, [on_path]) == [fight]
    assert walking.live_patrols(two_patrols.patrols, [off_path]) == []
    assert walking.live_patrols(two_patrols.patrols, [FIGHT_MOB, OTHER_MOB]) == [fight, other]
    assert walking.live_patrols(two_patrols.patrols, []) == []


async def test_a_walk_with_no_map_counts_as_clear_of_patrols(real_walks):
    client = _client()
    client.zone = "Test/T_Unmapped"

    assert await walking.passes_clear_of_patrols(_machine(), client, (2800, 1000, 0))


async def test_cancelling_a_patrol_check_stops_its_plan(real_walks, monkeypatch):
    loop = asyncio.get_running_loop()
    planning, ended = asyncio.Event(), asyncio.Event()
    stopped: list[bool] = []

    import numpy as np  # noqa: PLC0415
    from bartleby.runtime.movement.patrols import Patrol  # noqa: PLC0415

    class _SlowPlanner:
        # A patrol with its mob on it, so the check gets as far as planning.
        patrols = [Patrol("Ghosts 01", "Ghost", 200, 1, np.array([OTHER_MOB], dtype=float))]

        def route(self, start, goal, avoid, stop=None):
            loop.call_soon_threadsafe(planning.set)
            # The deadline only bounds the failing case, where nothing ever stops the plan.
            stopped.append(stop is not None and stop.wait(2.0))
            loop.call_soon_threadsafe(ended.set)

    async def _load(zone):
        return _SlowPlanner()

    monkeypatch.setattr(walking, "load_planner", _load)
    client = _client()
    _alive(client, OTHER_MOB)
    check = asyncio.create_task(walking.passes_clear_of_patrols(_machine(), client, (2800, 1000, 0)))
    await asyncio.wait_for(planning.wait(), 5.0)

    check.cancel()

    with pytest.raises(asyncio.CancelledError):
        await check
    await ended.wait()
    assert stopped == [True]


async def test_a_walks_span_says_whether_it_was_into_a_fight_and_what_watching_mobs_cost(
    two_patrols, monkeypatch, tmp_path
):
    import json  # noqa: PLC0415

    from bartleby.runtime import run_trace  # noqa: PLC0415

    monkeypatch.setenv("BARTLEBOT_DEV", "1")
    client = _client()
    _fight, _started, trigger = _ghosts(client)
    path = run_trace.start(lambda c: 1, tmp_path)
    try:
        await walking.walk_clients(_machine(), [client], (3800.0, 1800.0, 0.0))
    finally:
        run_trace.stop()
        trigger.cancel()

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    walk = next(r for r in records if r.get("kind") == "span" and r.get("name") == "walk")
    assert walk["attrs"]["fight"] is False
    assert walk["attrs"]["mob_reads"] > 0
    for field in ("mob_read_s", "mob_read_max", "list_read_s"):
        assert walk["attrs"][field] >= 0, field


# --- player numbers ---------------------------------------------------------------------------


def test_a_client_is_numbered_by_its_place_among_the_runs_players():
    party = [FakeClient(), FakeClient(), FakeClient()]
    machine = FakeMachine()
    machine.clients = party

    assert walking.player_numbers(machine, [party[1]]) == [2]
    assert walking.player_numbers(machine, [party[2], party[0]]) == [3, 1]


def test_without_the_runs_players_clients_are_numbered_in_the_order_given():
    party = [FakeClient(), FakeClient()]
    machine = FakeMachine()

    assert walking.player_numbers(machine, party[1:]) == [1], "a machine that lists no players"
    machine.clients = party[:1]
    assert walking.player_numbers(machine, [party[1], party[0]]) == [1, 2], "one it does not list"


async def test_a_walk_of_some_players_is_labeled_with_their_player_numbers(monkeypatch, walk_double):
    party = [FakeClient(), FakeClient(), FakeClient()]
    machine = FakeMachine()
    machine.clients = party
    numbers = []

    async def walk(machine, client, number, *args, **kwargs):
        numbers.append(number)
        return await walk_double(machine, client, number, *args, **kwargs)

    monkeypatch.setattr(walking, "walk_one", walk)
    await walking.walk_clients(machine, [party[1]], XYZ(0, 0, 0))

    assert numbers == [2]


# --- a goal that moves (Stage 5 of #340) -------------------------------------------------------


def _drifting(start, velocity):
    """A goal at *start* moving at *velocity* (units a second, x and y) from now: a wisp's
    position, read afresh each call. Its reads are counted."""
    began = time.monotonic()
    reads = []

    async def goal():
        t = time.monotonic() - began
        reads.append(t)
        return (start[0] + velocity[0] * t, start[1] + velocity[1] * t, start[2])

    goal.reads = reads
    return goal


async def test_a_walk_to_a_goal_that_moves_follows_it_and_ends_within_reach(real_walks):
    client = _client()
    goal = _drifting((2400.0, 1000.0, 0.0), (0.0, 300.0))

    [walked] = await walking.walk_clients(_machine(), [client], goal, reach=300.0)

    assert walked.ok, walked.describe()
    here, there = walked.result.position, walked.result.goal
    assert there[1] > 1100  # where it read last, not where it began
    assert ((here[0] - there[0]) ** 2 + (here[1] - there[1]) ** 2) ** 0.5 <= 300
    assert len(goal.reads) > 5


async def test_a_goal_gone_before_the_walk_is_arrived_with_nothing_walked(real_walks):
    client = _client()

    async def gone():
        return None

    [walked] = await walking.walk_clients(_machine(), [client], gone)

    assert walked.ok and "gone" in walked.result.detail
    assert client.inputs == []


async def test_a_walk_inside_a_lease_its_code_holds_refuses_rather_than_waiting_on_itself():
    """Its client's walk would wait behind that lease forever (Stage 5 of #301)."""
    client = FakeClient()
    machine = FakeMachine()

    async with machine.arbiter.acquire(client, Owner.HOTKEY, detail="step"):
        with pytest.raises(RuntimeError, match="inside a lease"):
            await asyncio.wait_for(walking.walk_clients(machine, [client], (1.0, 2.0, 0.0)), 1.0)

    assert not client.walk_to.await_count
