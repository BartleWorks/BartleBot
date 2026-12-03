"""The ambient session's late helpers (#353): a fight no node started staggers by the duel it resolves to.

A helper in a late step of that duel waits its round short of the fight, or where it stands if it
ports, watches the fight through the players already in it, and walks or ports in during that
round's planning phase. Every other helper joins at once, as before.

Each test drives the duel's round and phase itself (:class:`_Duel`), as every client in the fight
reads them, and stands in for each player's combat with :func:`_combat`, which runs until the test
ends the fight, holding each round's cast through the run's RoundHold as the watched combat does.
A walk to the hold point leaves a client there; a walk to the fight's center takes it in.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from bartleby.runtime.arbiter import Arbiter
from bartleby.runtime.combat import fight as core_fight
from bartleby.runtime.combat import hold as core_hold
from bartleby.runtime.combat import late_join
from bartleby.runtime.combat.hold import FirstCastHold, RoundHold
from bartleby.runtime.timing import AMBIENT_HELP_HOLD
from bartleby.shared.strategy_models import EntryStep
from wizwalker import XYZ
from wizwalker.memory import DuelPhase

from bartlebot.bot import ambient_combat
from bartlebot.bot.ambient_combat import AmbientSession
from bartlebot.bot.machine import BotMachine
from bartlebot.nodes import combat_runner, node_helpers
from bartlebot.nodes.combat_and_healing import collect_wisps
from tests.conftest import FakeClient, moves, see_each_other
from tests.node_helper_patches import set_helper

HOME = "WizardCity/WC_Streets/Unicorn_Way"
_HOLD = (50.0, 100.0, 0.0)
_CENTER = (500.0, 600.0, 0.0)  # FakeClient's duel.position()
_OTHER_CENTER = (9000.0, 9000.0, 0.0)


def _config() -> dict:
    return {
        "initial": "roam",
        "recovery_state": "recover",
        "states": [
            {"id": "roam", "node_type": "mock", "params": {}},
            {"id": "recover", "node_type": "mock", "params": {}},
        ],
        "transitions": [{"trigger": "advance", "source": "roam", "dest": "roam"}],
    }


class _Duel:
    """A fight the test drives: its round and phase, read alike by every client in it."""

    def __init__(self, clients: list, round_num: int = 1, phase: DuelPhase = DuelPhase.pre_planning):
        self.round = round_num
        self.phase = phase
        self.over = asyncio.Event()
        for client in clients:
            client.duel.round_num = AsyncMock(side_effect=lambda: self.round)
            client.duel.duel_phase = AsyncMock(side_effect=lambda: self.phase)

    def planning(self, round_num: int) -> None:
        self.round, self.phase = round_num, DuelPhase.planning


def _client(x: float = 0.0) -> FakeClient:
    client = FakeClient()
    client.zone_name.return_value = HOME
    client.body.position.return_value = XYZ(x, 0.0, 0.0)
    return client


def _walks(clients: list, duels: dict, walked_in: list, *, gates: dict | None = None) -> None:
    """A walk to the hold point leaves its client standing there; one to its duel's center takes it in.

    Each walk-in is recorded as (player number, round, phase). A client in *gates* waits for its
    event before it gets in.
    """
    gates = gates or {}
    for number, client in enumerate(clients, start=1):

        async def _walk(target, number=number, client=client):
            where = tuple(target)
            if where == _HOLD:
                client.body.position.return_value = XYZ(*_HOLD)
            elif where in (_CENTER, _OTHER_CENTER) and client in duels:
                if number in gates:
                    await gates[number].wait()
                walked_in.append((number, duels[client].round, duels[client].phase))
                client.in_battle.return_value = True
            else:
                client.body.position.return_value = XYZ(*where)

        client.walk_to.side_effect = _walk


def _combat(duels: dict, events: list, watches: list, *, on_cast=None):
    """Stands in for each player's watched combat: its start, and each round's cast once the hold lets it go."""

    async def _fight(client, _dsl, watch, number=None):
        duel = duels[client]
        watches.append(watch)
        events.append(("starts", number, duel.round))
        cast_in = 0
        while not duel.over.is_set():
            if duel.phase is DuelPhase.planning and duel.round > cast_in:
                await watch.hold_round(SimpleNamespace(client=client))
                cast_in = duel.round
                events.append(("casts", number, duel.round))
                if on_cast is not None:
                    on_cast(number, duel.round, watch)
            await asyncio.sleep(0.001)
        client.in_battle.return_value = False

    return _fight


@pytest.fixture
def fast(monkeypatch):
    """Every poll at a millisecond, so a test's fight runs in its own time; no ceiling is shortened."""
    set_helper(monkeypatch, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(ambient_combat, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(combat_runner, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(combat_runner, "COMBAT_TP_RETRY_INTERVAL", 0.01)
    monkeypatch.setattr(combat_runner, "COMBAT_DROP_MESSAGE_TIMEOUT", 0)
    monkeypatch.setattr(late_join, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(core_hold, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(core_fight, "POLL_INTERVAL", 0.001)


@pytest.fixture
def fight(monkeypatch, fast):
    """Everything outside the session's own logic, patched where the session looks it up.

    ``fight.steps`` is the duel's entry; ``fight.duels`` maps each client to the duel it reads.
    """
    state = SimpleNamespace(steps=[], duels={}, events=[], watches=[], on_cast=None, poll_drops=AsyncMock())

    def resolve(_machine, use_default_strategy, num_clients, ambient=False):
        return ([f"dsl-{n}" for n in range(num_clients)], state.steps, [], "test strategy", None)

    async def run_combat(client, dsl, watch, number=None):
        await _combat(state.duels, state.events, state.watches, on_cast=state.on_cast)(client, dsl, watch, number)

    async def to_the_hold_point(_machine, client, _index, _spot):
        await client.walk_to(XYZ(*_HOLD))

    monkeypatch.setattr(combat_runner, "resolve_combat", resolve)
    monkeypatch.setattr(combat_runner, "seed_chat_baselines", AsyncMock())
    monkeypatch.setattr(combat_runner, "poll_combat_drops", state.poll_drops)
    monkeypatch.setattr(combat_runner, "wait_turn_near_spot", to_the_hold_point)
    monkeypatch.setattr(core_fight, "_run_combat", run_combat)
    monkeypatch.setattr(ambient_combat, "_go_to_hub", AsyncMock(return_value=True))
    monkeypatch.setattr(collect_wisps, "collect_as_group", AsyncMock())
    return state


async def _until(condition, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.001)


def _watching(machine: BotMachine) -> asyncio.Task:
    return asyncio.create_task(machine._ambient_combat_watcher())


async def _finish(machine: BotMachine, watcher: asyncio.Task, fight) -> None:
    """End every duel, then wait for the session to finish and the FSM to run again."""
    for duel in fight.duels.values():
        duel.over.set()
    await _until(lambda: fight.poll_drops.await_count >= 1 and not machine.is_paused)
    machine.stop()
    await asyncio.wait_for(watcher, timeout=2.0)


def _casts(fight, number: int, round_num: int) -> bool:
    return ("casts", number, round_num) in fight.events


def _logged(caplog, text: str, level: int = logging.INFO) -> bool:
    return any(text in r.getMessage() and r.levelno == level for r in caplog.records)


# ---------------------------------------------------------------------------
# Done when: a duel with no late step, as before
# ---------------------------------------------------------------------------


async def test_a_duel_with_no_late_step_joins_holds_and_fights_as_before(fight):
    """The helper joins at once, the fighter's first cast waits for it, and no round hold is made."""
    helper, fighter = _client(x=2000.0), _client()
    fighter.in_battle.return_value = True
    fight.steps = [EntryStep(players=[2]), EntryStep(players=[1])]
    duel = _Duel([helper, fighter])
    fight.duels = {helper: duel, fighter: duel}
    walked_in = []
    _walks([helper, fighter], fight.duels, walked_in)
    machine = BotMachine(arbiter=Arbiter(), clients=[helper, fighter], config=_config(), node_registry={})

    watcher = _watching(machine)
    await _until(lambda: helper.in_battle.return_value is True)
    await _until(lambda: len(fight.watches) == 2)
    await _finish(machine, watcher, fight)

    assert moves(helper)[0] == _CENTER  # straight in, no hold point
    # Not started at the first poll: the fighter's first cast waited for the helper to get in.
    assert [e[1] for e in fight.events if e[0] == "starts"] == [1, 2]
    assert all(watch.round_hold is None for watch in fight.watches)


# ---------------------------------------------------------------------------
# Done when: a helper at round 1 waits short of the fight and joins in its planning phase
# ---------------------------------------------------------------------------


async def test_a_round_1_helper_waits_short_of_the_fight_and_walks_in_during_round_1s_planning(fight, caplog):
    caplog.set_level(logging.DEBUG)
    helper, fighter = _client(x=2000.0), _client()
    fighter.in_battle.return_value = True
    fight.steps = [EntryStep(players=[2]), EntryStep(players=[1], round=1)]
    duel = _Duel([helper, fighter])
    fight.duels = {helper: duel, fighter: duel}
    walked_in, arrives = [], asyncio.Event()
    _walks([helper, fighter], fight.duels, walked_in, gates={1: arrives})
    machine = BotMachine(arbiter=Arbiter(), clients=[helper, fighter], config=_config(), node_registry={})

    watcher = _watching(machine)
    # The first-cast hold leaves the late helper out: the fighter's combat starts while it waits.
    await _until(lambda: ("starts", 2, 1) in fight.events)
    await _until(lambda: moves(helper) == [_HOLD])
    await asyncio.sleep(0.05)
    assert not walked_in

    duel.planning(1)
    await _until(lambda: helper.walk_to.await_count == 2)  # walking in now
    await asyncio.sleep(0.05)
    assert not _casts(fight, 2, 1)  # the fighter's round-1 cast waits for it (RoundHold)

    arrives.set()
    await _until(lambda: _casts(fight, 2, 1) and _casts(fight, 1, 1))
    await _finish(machine, watcher, fight)

    assert walked_in == [(1, 1, DuelPhase.planning)]
    assert moves(helper)[:2] == [_HOLD, _CENTER]
    assert _logged(caplog, "Ambient combat: P1 is to join in round 1")
    assert _logged(caplog, "P1 walks in during round 1's planning phase")


async def test_the_round_hold_counts_from_when_the_first_cast_hold_saw_the_round_begin():
    """Its first ask comes once the first cast is released; counting from then would run past the game's timer."""

    class _Clock:
        now = 130.0

        def __call__(self):
            return self.now

    clock = _Clock()
    fighter, helper = FakeClient(), FakeClient()
    fighter.duel.round_num = AsyncMock(return_value=1)

    async def _planning():
        clock.now += 1.0
        return DuelPhase.planning

    fighter.duel.duel_phase = AsyncMock(side_effect=_planning)
    session = AmbientSession(machine=MagicMock(), clients=[fighter, helper], fighters=[fighter], clock=clock)
    first_cast = FirstCastHold([helper], started=90.0, clock=clock)
    first_cast.planning_at = 100.0
    session.joined_at[helper] = 112.0  # its join restarted the game's timer
    rounds = RoundHold(clock=clock)
    rounds.expect(object(), 1)

    await session._seed(fighter, first_cast, rounds)
    await asyncio.wait_for(rounds.wait(fighter, 1), 5)

    assert clock.now == pytest.approx(112.0 + AMBIENT_HELP_HOLD)


async def test_a_first_cast_hold_that_never_saw_planning_seeds_nothing():
    fighter = FakeClient()
    session = AmbientSession(machine=MagicMock(), clients=[fighter], fighters=[fighter])
    rounds = MagicMock()

    await session._seed(fighter, FirstCastHold([], started=0.0), rounds)

    rounds.planning_began.assert_not_called()


# ---------------------------------------------------------------------------
# Done when: a fighter pulled in whose step is late fights as it is
# ---------------------------------------------------------------------------


async def test_a_fighter_whose_step_is_late_keeps_fighting_and_the_fight_is_not_held_for_it(fight, caplog):
    caplog.set_level(logging.DEBUG)
    helper, fighter = _client(x=2000.0), _client()
    fighter.in_battle.return_value = True
    fight.steps = [EntryStep(players=[1]), EntryStep(players=[2], round=2)]
    duel = _Duel([helper, fighter], phase=DuelPhase.planning)
    fight.duels = {helper: duel, fighter: duel}
    walked_in = []
    _walks([helper, fighter], fight.duels, walked_in)
    machine = BotMachine(arbiter=Arbiter(), clients=[helper, fighter], config=_config(), node_registry={})

    watcher = _watching(machine)
    await _until(lambda: _casts(fight, 2, 1) and _casts(fight, 1, 1))
    duel.planning(2)
    await _until(lambda: _casts(fight, 2, 2) and _casts(fight, 1, 2))
    await _finish(machine, watcher, fight)

    assert moves(helper)[0] == _CENTER  # with the team: no hold point
    assert all(watch.round_hold is None for watch in fight.watches)
    assert _logged(
        caplog,
        "P2 is in the fight already, though its step joins in round 2; it fights as it is",
        logging.DEBUG,
    )


# ---------------------------------------------------------------------------
# Done when: the fight ending before a late helper's round
# ---------------------------------------------------------------------------


async def test_a_fight_over_before_the_helpers_round_leaves_it_out_and_it_goes_home(fight):
    helper, fighter = _client(x=2000.0), _client()
    fighter.in_battle.return_value = True
    fight.steps = [EntryStep(players=[2]), EntryStep(players=[1], round=2)]
    duel = _Duel([helper, fighter])
    fight.duels = {helper: duel, fighter: duel}
    walked_in = []
    _walks([helper, fighter], fight.duels, walked_in)
    machine = BotMachine(arbiter=Arbiter(), clients=[helper, fighter], config=_config(), node_registry={})

    watcher = _watching(machine)
    await _until(lambda: moves(helper) == [_HOLD])
    duel.planning(1)
    await _until(lambda: _casts(fight, 2, 1))
    await _finish(machine, watcher, fight)

    assert not walked_in
    assert _CENTER not in moves(helper)
    assert moves(helper)[-1] == (2000.0, 0.0, 0.0)  # back to its start, as any helper that never got in
    assert not any(e[1] == 1 for e in fight.events)


# ---------------------------------------------------------------------------
# Who is waited for
# ---------------------------------------------------------------------------


async def test_a_late_step_player_that_isnt_helping_is_never_waited_for(fight):
    """In another zone with no port routes, it is left where it is: no round waits for it."""
    elsewhere, fighter = _client(), _client()
    see_each_other(elsewhere)
    see_each_other(fighter)
    elsewhere.zone_name.return_value = "Elsewhere"
    fighter.in_battle.return_value = True
    fight.steps = [EntryStep(players=[2]), EntryStep(players=[1], round=2)]
    duel = _Duel([fighter], phase=DuelPhase.planning)
    fight.duels = {fighter: duel}
    machine = BotMachine(arbiter=Arbiter(), clients=[elsewhere, fighter], config=_config(), node_registry={})

    watcher = _watching(machine)
    await _until(lambda: _casts(fight, 2, 1))
    duel.planning(2)
    await _until(lambda: _casts(fight, 2, 2))  # within the test's 5 s, not after AMBIENT_HELP_HOLD
    await _finish(machine, watcher, fight)

    assert all(watch.round_hold is None for watch in fight.watches)
    elsewhere.walk_to.assert_not_awaited()


async def test_a_session_that_moves_nobody_waits_for_nobody(fight):
    """may_move=False: the watcher couldn't get the node out of the way, so there are no helpers to wait for."""
    late, fighter = _client(x=2000.0), _client()
    fighter.in_battle.return_value = True
    fight.steps = [EntryStep(players=[2]), EntryStep(players=[1], round=2)]
    duel = _Duel([late, fighter], phase=DuelPhase.planning)
    fight.duels = {late: duel, fighter: duel}
    machine = BotMachine(arbiter=Arbiter(), clients=[late, fighter], config=_config(), node_registry={})
    session = AmbientSession(machine, [late, fighter], [fighter], may_move=False)

    running = asyncio.create_task(session.run())
    await _until(lambda: _casts(fight, 2, 1))
    duel.planning(2)
    await _until(lambda: _casts(fight, 2, 2))
    duel.over.set()
    await asyncio.wait_for(running, 5)

    assert session.late == {}
    assert all(watch.round_hold is None for watch in fight.watches)
    late.walk_to.assert_not_awaited()


def test_only_a_helper_is_late_and_a_relaunched_player_joins_at_once():
    machine = MagicMock()
    fighter, helper, relaunched, idle = FakeClient(), FakeClient(), FakeClient(), FakeClient()
    session = AmbientSession(machine, [fighter, helper, relaunched, idle], [fighter], rejoining=[relaunched])
    session.helpers = {helper: fighter, relaunched: fighter}
    steps = [EntryStep(players=[1]), EntryStep(players=[2, 3, 4], round=2)]

    session._find_late(steps)

    assert session.late == {helper: 2}


def test_a_duel_with_no_late_step_has_no_late_helpers():
    machine = MagicMock()
    fighter, helper = FakeClient(), FakeClient()
    session = AmbientSession(machine, [fighter, helper], [fighter])
    session.helpers = {helper: fighter}

    session._find_late([EntryStep(players=[1]), EntryStep(players=[2])])

    assert session.late == {}
    machine.log.assert_not_called()


# ---------------------------------------------------------------------------
# A late porter
# ---------------------------------------------------------------------------


async def test_a_late_porter_waits_where_it_stands_and_ports_in_during_its_round(fight, monkeypatch):
    fighter, team, late = _client(), _client(x=3000.0), _client(x=4000.0)
    for client in (fighter, team, late):
        see_each_other(client)
    team.zone_name.return_value = "Elsewhere"
    late.zone_name.return_value = "Elsewhere"
    fighter.in_battle.return_value = True
    fight.steps = [EntryStep(players=[1]), EntryStep(players=[2]), EntryStep(players=[3], round=2)]
    duel = _Duel([fighter, team, late])
    fight.duels = {fighter: duel, team: duel, late: duel}
    walked_in = []
    _walks([fighter, team, late], fight.duels, walked_in)
    machine = BotMachine(arbiter=Arbiter(), clients=[fighter, team, late], config=_config(), node_registry={})
    machine.port_map = MagicMock()
    ported = []

    async def port_waves(_machine, _clients, waiting, arrived, _port_map):
        assert arrived == [fighter]
        ported.append((list(waiting), duel.round, duel.phase))
        for client in waiting:
            client.zone_name.return_value = HOME
        see_each_other(fighter, *[c for c in (team, late) if c.zone_name.return_value == HOME])
        await node_helpers.read_sightings([fighter, team, late], machine)
        return []

    monkeypatch.setattr(ambient_combat.port_map, "port_waves", AsyncMock(side_effect=port_waves))

    watcher = _watching(machine)
    await _until(lambda: team.in_battle.return_value is True)
    duel.planning(1)
    await _until(lambda: _casts(fight, 1, 1) and _casts(fight, 2, 1))
    assert [who for who, *_ in ported] == [[team]]  # the late porter stays where it stands

    duel.planning(2)
    await _until(lambda: late.in_battle.return_value is True)
    await _until(lambda: _casts(fight, 3, 2))
    await _finish(machine, watcher, fight)

    assert ported == [([team], 1, DuelPhase.pre_planning), ([late], 2, DuelPhase.planning)]
    assert _HOLD not in moves(late)


# ---------------------------------------------------------------------------
# Called off, and several fights
# ---------------------------------------------------------------------------


# A known flake (#369): fails under -n auto load, and passes alone.
# See tests/CLAUDE.md, "Known flakes are marked".
@pytest.mark.flaky(reruns=2)
async def test_a_flee_called_for_calls_off_a_late_helpers_join(fight):
    helper, fighter = _client(x=2000.0), _client()
    fighter.in_battle.return_value = True
    fight.steps = [EntryStep(players=[2]), EntryStep(players=[1], round=2)]
    duel = _Duel([helper, fighter])
    fight.duels = {helper: duel, fighter: duel}
    walked_in = []
    _walks([helper, fighter], fight.duels, walked_in)
    fight.on_cast = lambda number, round_num, watch: watch.flee_all("The fight ran past its time limit")
    machine = BotMachine(arbiter=Arbiter(), clients=[helper, fighter], config=_config(), node_registry={})

    watcher = _watching(machine)
    await _until(lambda: moves(helper) == [_HOLD])
    duel.planning(1)
    await _until(lambda: _casts(fight, 2, 1))
    duel.planning(2)  # the helper's round: but the fight is being fled
    await asyncio.sleep(0.1)
    await _finish(machine, watcher, fight)

    assert not walked_in
    assert _CENTER not in moves(helper)


async def test_a_late_helper_holds_only_the_fight_it_joins(fight):
    """Fight B's round-2 cast is not held for a helper joining fight A: two fights are never in step."""
    fighter_a, fighter_b, helper = _client(), _client(x=8000.0), _client(x=2000.0)
    fighter_a.in_battle.return_value = True
    fighter_b.in_battle.return_value = True
    fighter_b.duel.position = AsyncMock(return_value=XYZ(*_OTHER_CENTER))
    fight.steps = [EntryStep(players=[1]), EntryStep(players=[2]), EntryStep(players=[3], round=2)]
    duel_a = _Duel([fighter_a, helper], phase=DuelPhase.planning)
    duel_b = _Duel([fighter_b], round_num=2, phase=DuelPhase.planning)
    fight.duels = {fighter_a: duel_a, fighter_b: duel_b, helper: duel_a}
    walked_in, arrives = [], asyncio.Event()
    _walks([fighter_a, fighter_b, helper], fight.duels, walked_in, gates={3: arrives})
    machine = BotMachine(arbiter=Arbiter(), clients=[fighter_a, fighter_b, helper], config=_config(), node_registry={})

    watcher = _watching(machine)
    await _until(lambda: _casts(fight, 1, 1))
    await _until(lambda: _casts(fight, 2, 2))  # fight B casts round 2 while the helper waits for fight A's
    assert not walked_in

    duel_a.planning(2)
    await _until(lambda: helper.walk_to.await_count == 2)
    await asyncio.sleep(0.05)
    assert not _casts(fight, 1, 2)  # fight A's round 2 waits for it
    arrives.set()
    await _until(lambda: _casts(fight, 1, 2) and _casts(fight, 3, 2))
    await _finish(machine, watcher, fight)

    assert walked_in == [(3, 2, DuelPhase.planning)]
